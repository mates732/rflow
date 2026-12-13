"""ICF Scorer — 4-dimension prospect scoring with evidence citations.

Scores prospects on:
1. ICP Fit (0-100): How well the company matches the Ideal Customer Profile
2. Contactability (0-100): Likelihood of reaching a decision-maker
3. Purchase Intent (0-100): Signals the company is in-market
4. Operational Fit (0-100): Technical/compatibility fit with our product

Each dimension is scored from validated observations and profile facts with
full evidence citations for auditability.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Union

from rflow.config import rFlowConfig
from rflow.database_config import validate_sqlite_path
from rflow.models.company import Company
from rflow.models.prospect import Prospect
from rflow.state import StateManager

logger = logging.getLogger("rflow.icf_scorer")

# Type alias for company/prospect that can be dict or model
CompanyLike = Union[Company, dict]
ProspectLike = Union[Prospect, dict]


def _get_attr(obj: Any, key: str, default: Any = None) -> Any:
    """Get attribute from dict or model object."""
    if hasattr(obj, key):
        return getattr(obj, key, default)
    if isinstance(obj, dict):
        return obj.get(key, default)
    return default


@dataclass(frozen=True)
class EvidenceCitation:
    """A single piece of evidence supporting a score dimension."""
    source: str  # e.g., "observation", "company_profile_fact", "contact"
    source_id: str  # ID of the source record
    excerpt: str  # Relevant text excerpt
    weight: float  # 0.0-1.0, contribution to dimension score
    fact_key: str = ""  # For profile facts: the fact_key


@dataclass(frozen=True)
class DimensionScore:
    """Score for one ICF dimension with evidence."""
    dimension: str  # "icp_fit", "contactability", "purchase_intent", "operational_fit"
    score: int  # 0-100
    evidence: list[EvidenceCitation]
    reasoning: str


@dataclass(frozen=True)
class ICFScoreResult:
    """Complete ICF scoring result for a prospect."""
    prospect_id: str
    company_id: str
    icp_fit: DimensionScore
    contactability: DimensionScore
    purchase_intent: DimensionScore
    operational_fit: DimensionScore
    total_score: int  # Sum of all four dimensions (0-400)
    calculated_at: str
    environment: str


class ICFScorer:
    """Scores prospects on four ICF dimensions using validated evidence."""

    # Signal codes that indicate positive ICP fit
    ICP_POSITIVE_SIGNALS = {
        "HIRING_SIGNAL",
        "TECH_STACK_MATCH",
        "COMPANY_SIZE_MATCH",
        "INDUSTRY_MATCH",
        "GEOGRAPHY_MATCH",
        "FUNDING_RECENT",
        "GROWTH_SIGNAL",
    }

    # Signal codes that indicate purchase intent
    INTENT_SIGNALS = {
        "HIRING_SIGNAL",
        "FUNDING_RECENT",
        "TECH_EVALUATION",
        "VENDOR_COMPARISON",
        "RFP_ACTIVE",
        "BUDGET_APPROVED",
        "EXPANSION_PLAN",
    }

    # Signal codes that indicate operational fit
    OPERATIONAL_FIT_SIGNALS = {
        "TECH_STACK_MATCH",
        "INTEGRATION_READY",
        "API_AVAILABLE",
        "WEBHOOK_SUPPORT",
        "SSO_READY",
        "COMPLIANCE_READY",
    }

    # Signal codes that indicate contactability
    CONTACTABILITY_SIGNALS = {
        "CONTACT_FOUND",
        "BUSINESS_CONTACT",
        "DECISION_MAKER_IDENTIFIED",
        "EMAIL_VERIFIED",
        "PHONE_VERIFIED",
        "LINKEDIN_VERIFIED",
    }

    def __init__(self, state: StateManager, config: rFlowConfig):
        self.state = state
        self.config = config
        self.icp_config = config.icp

    async def score_prospect(self, prospect_id: str) -> ICFScoreResult:
        """Score a single prospect on all four ICF dimensions."""
        prospect = await self.state.get_prospect(prospect_id)
        if not prospect:
            raise ValueError(f"Prospect {prospect_id} not found")

        company = await self.state.get_company(prospect.company_id)
        if not company:
            raise ValueError(f"Company {prospect.company_id} not found")

        # Handle both dict and Company model
        company_id = _get_attr(company, "id")

        # Gather all evidence for this prospect's company
        observations = await self.state.get_observations(company_id=company_id, limit=500)
        profile_facts = await self._get_profile_facts(company_id)
        contacts = await self.state.get_contacts_for_company(company_id=company_id)

        # Score each dimension
        icp_fit = self._score_icp_fit(company, observations, profile_facts)
        contactability = self._score_contactability(prospect, company, observations, contacts)
        purchase_intent = self._score_purchase_intent(company, observations, profile_facts)
        operational_fit = self._score_operational_fit(company, observations, profile_facts)

        total = icp_fit.score + contactability.score + purchase_intent.score + operational_fit.score

        # Collect all evidence citations
        all_evidence = {
            "icp_fit": [e.__dict__ for e in icp_fit.evidence],
            "contactability": [e.__dict__ for e in contactability.evidence],
            "purchase_intent": [e.__dict__ for e in purchase_intent.evidence],
            "operational_fit": [e.__dict__ for e in operational_fit.evidence],
        }

        result = ICFScoreResult(
            prospect_id=prospect_id,
            company_id=company_id,
            icp_fit=icp_fit,
            contactability=contactability,
            purchase_intent=purchase_intent,
            operational_fit=operational_fit,
            total_score=total,
            calculated_at=datetime.now(UTC).isoformat(),
            environment=self.state.environment,
        )

        # Persist to database
        await self._persist_score(result, all_evidence)

        return result

    async def score_batch(self, prospect_ids: list[str]) -> list[ICFScoreResult]:
        """Score multiple prospects."""
        results = []
        for pid in prospect_ids:
            try:
                result = await self.score_prospect(pid)
                results.append(result)
            except Exception as e:
                logger.error("Failed to score prospect %s: %s", pid, e)
        return results

    def _score_icp_fit(
        self,
        company: CompanyLike,
        observations: list[dict],
        profile_facts: list[dict],
    ) -> DimensionScore:
        """Score ICP Fit (0-100): How well company matches Ideal Customer Profile."""
        evidence = []
        score = 0
        reasoning_parts = []

        # Industry match (0-30 points)
        industry_score, ind_evidence = self._check_industry_match(company, profile_facts)
        score += industry_score
        evidence.extend(ind_evidence)
        if industry_score > 0:
            reasoning_parts.append(f"Industry match: {industry_score}/30")

        # Company size match (0-20 points)
        size_score, size_evidence = self._check_company_size_match(company, profile_facts)
        score += size_score
        evidence.extend(size_evidence)
        if size_score > 0:
            reasoning_parts.append(f"Company size match: {size_score}/20")

        # Geography match (0-15 points)
        geo_score, geo_evidence = self._check_geography_match(company, profile_facts)
        score += geo_score
        evidence.extend(geo_evidence)
        if geo_score > 0:
            reasoning_parts.append(f"Geography match: {geo_score}/15")

        # Positive signals from observations (0-35 points)
        signal_score, signal_evidence = self._score_positive_signals(
            observations, self.ICP_POSITIVE_SIGNALS, max_points=35
        )
        score += signal_score
        evidence.extend(signal_evidence)
        if signal_score > 0:
            reasoning_parts.append(f"Positive ICP signals: {signal_score}/35")

        return DimensionScore(
            dimension="icp_fit",
            score=min(score, 100),
            evidence=evidence,
            reasoning="; ".join(reasoning_parts) or "No positive ICP indicators found",
        )

    def _score_contactability(
        self,
        prospect: ProspectLike,
        company: CompanyLike,
        observations: list[dict],
        contacts: list[dict],
    ) -> DimensionScore:
        """Score Contactability (0-100): Likelihood of reaching a decision-maker."""
        evidence = []
        score = 0
        reasoning_parts = []

        # Has verified contact email (0-40 points)
        email_score, email_evidence = self._score_email_verification(prospect, contacts)
        score += email_score
        evidence.extend(email_evidence)
        if email_score > 0:
            reasoning_parts.append(f"Verified email: {email_score}/40")

        # Decision-maker identified (0-30 points)
        dm_score, dm_evidence = self._score_decision_maker(contacts)
        score += dm_score
        evidence.extend(dm_evidence)
        if dm_score > 0:
            reasoning_parts.append(f"Decision-maker identified: {dm_score}/30")

        # Contact signals from observations (0-30 points)
        signal_score, signal_evidence = self._score_positive_signals(
            observations, self.CONTACTABILITY_SIGNALS, max_points=30
        )
        score += signal_score
        evidence.extend(signal_evidence)
        if signal_score > 0:
            reasoning_parts.append(f"Contact signals: {signal_score}/30")

        return DimensionScore(
            dimension="contactability",
            score=min(score, 100),
            evidence=evidence,
            reasoning="; ".join(reasoning_parts) or "No contactability indicators found",
        )

    def _score_purchase_intent(
        self,
        company: CompanyLike,
        observations: list[dict],
        profile_facts: list[dict],
    ) -> DimensionScore:
        """Score Purchase Intent (0-100): Signals company is in-market."""
        evidence = []
        score = 0
        reasoning_parts = []

        # Intent signals from observations (0-50 points)
        signal_score, signal_evidence = self._score_positive_signals(
            observations, self.INTENT_SIGNALS, max_points=50
        )
        score += signal_score
        evidence.extend(signal_evidence)
        if signal_score > 0:
            reasoning_parts.append(f"Intent signals: {signal_score}/50")

        # Profile facts indicating growth/buying (0-30 points)
        growth_score, growth_evidence = self._score_growth_indicators(profile_facts)
        score += growth_score
        evidence.extend(growth_evidence)
        if growth_score > 0:
            reasoning_parts.append(f"Growth indicators: {growth_score}/30")

        # Hiring signals from ICP config (0-20 points)
        hiring_score, hiring_evidence = self._score_hiring_signals(company, profile_facts)
        score += hiring_score
        evidence.extend(hiring_evidence)
        if hiring_score > 0:
            reasoning_parts.append(f"Hiring signals: {hiring_score}/20")

        return DimensionScore(
            dimension="purchase_intent",
            score=min(score, 100),
            evidence=evidence,
            reasoning="; ".join(reasoning_parts) or "No purchase intent signals found",
        )

    def _score_operational_fit(
        self,
        company: CompanyLike,
        observations: list[dict],
        profile_facts: list[dict],
    ) -> DimensionScore:
        """Score Operational Fit (0-100): Technical/compatibility fit."""
        evidence = []
        score = 0
        reasoning_parts = []

        # Tech stack compatibility (0-40 points)
        tech_score, tech_evidence = self._score_tech_compatibility(observations, profile_facts)
        score += tech_score
        evidence.extend(tech_evidence)
        if tech_score > 0:
            reasoning_parts.append(f"Tech stack compatibility: {tech_score}/40")

        # Integration readiness signals (0-35 points)
        integration_score, integration_evidence = self._score_positive_signals(
            observations, self.OPERATIONAL_FIT_SIGNALS, max_points=35
        )
        score += integration_score
        evidence.extend(integration_evidence)
        if integration_score > 0:
            reasoning_parts.append(f"Integration readiness: {integration_score}/35")

        # Operational scale fit (0-25 points)
        scale_score, scale_evidence = self._score_operational_scale(company, profile_facts)
        score += scale_score
        evidence.extend(scale_evidence)
        if scale_score > 0:
            reasoning_parts.append(f"Operational scale fit: {scale_score}/25")

        return DimensionScore(
            dimension="operational_fit",
            score=min(score, 100),
            evidence=evidence,
            reasoning="; ".join(reasoning_parts) or "No operational fit indicators found",
        )

    # ── Helper scoring methods ──

    def _check_industry_match(
        self, company: CompanyLike, profile_facts: list[dict]
    ) -> tuple[int, list[EvidenceCitation]]:
        """Check if company industry matches ICP industries."""
        company_industry = (_get_attr(company, "industry") or "").lower()
        if not company_industry:
            return 0, []

        icp_industries = [i.lower() for i in self.icp_config.industries]
        for icp_industry in icp_industries:
            if icp_industry in company_industry or company_industry in icp_industry:
                evidence = EvidenceCitation(
                    source="company",
                    source_id=_get_attr(company, "id"),
                    excerpt=f"Company industry: {_get_attr(company, 'industry', '')}",
                    weight=1.0,
                    fact_key="industry",
                )
                return 30, [evidence]
        return 0, []

    def _check_company_size_match(
        self, company: CompanyLike, profile_facts: list[dict]
    ) -> tuple[int, list[EvidenceCitation]]:
        """Check if company size matches ICP."""
        company_size = (_get_attr(company, "company_size") or "").lower()
        icp_size = (self.icp_config.company_size or "").lower()
        if not company_size or not icp_size:
            return 0, []

        # Simple overlap check - in reality would parse ranges
        if any(token in company_size for token in icp_size.split("-")):
            evidence = EvidenceCitation(
                source="company",
                source_id=_get_attr(company, "id"),
                excerpt=f"Company size: {_get_attr(company, 'company_size', '')}",
                weight=1.0,
                fact_key="company_size",
            )
            return 20, [evidence]
        return 0, []

    def _check_geography_match(
        self, company: CompanyLike, profile_facts: list[dict]
    ) -> tuple[int, list[EvidenceCitation]]:
        """Check if company geography matches ICP."""
        company_location = (_get_attr(company, "location") or "").lower()
        icp_geos = [g.lower() for g in self.icp_config.geography]
        for geo in icp_geos:
            if geo in company_location:
                evidence = EvidenceCitation(
                    source="company",
                    source_id=_get_attr(company, "id"),
                    excerpt=f"Company location: {_get_attr(company, 'location', '')}",
                    weight=1.0,
                    fact_key="location",
                )
                return 15, [evidence]
        return 0, []

    def _score_positive_signals(
        self, observations: list[dict], signal_codes: set[str], max_points: int
    ) -> tuple[int, list[EvidenceCitation]]:
        """Score based on presence of positive signal codes in observations."""
        evidence = []
        points_per_signal = max_points / max(len(signal_codes), 1)
        score = 0

        for obs in observations:
            signal_code = obs.get("signal_code", "")
            if signal_code in signal_codes:
                pts = min(int(points_per_signal), max_points - score)
                score += pts
                evidence.append(EvidenceCitation(
                    source="observation",
                    source_id=obs.get("id", ""),
                    excerpt=obs.get("value_text", "")[:200],
                    weight=1.0,
                    fact_key=signal_code,
                ))
                if score >= max_points:
                    break

        return min(score, max_points), evidence

    def _score_email_verification(
        self, prospect: ProspectLike, contacts: list[dict]
    ) -> tuple[int, list[EvidenceCitation]]:
        """Score based on email verification status."""
        evidence = []
        email = _get_attr(prospect, "email", "")
        email_status = _get_attr(prospect, "email_status", "")

        if email_status == "verified" and email:
            evidence.append(EvidenceCitation(
                source="prospect",
                source_id=_get_attr(prospect, "id"),
                excerpt=f"Verified email: {email}",
                weight=1.0,
                fact_key="email_verified",
            ))
            return 40, evidence
        elif email_status == "risky" and email:
            evidence.append(EvidenceCitation(
                source="prospect",
                source_id=_get_attr(prospect, "id"),
                excerpt=f"Risky email (catch-all): {email}",
                weight=0.5,
                fact_key="email_risky",
            ))
            return 20, evidence
        elif email:
            evidence.append(EvidenceCitation(
                source="prospect",
                source_id=_get_attr(prospect, "id"),
                excerpt=f"Unverified email: {email}",
                weight=0.2,
                fact_key="email_unverified",
            ))
            return 10, evidence
        return 0, []

    def _score_decision_maker(
        self, contacts: list[Any]
    ) -> tuple[int, list[EvidenceCitation]]:
        """Score based on decision-maker identification."""
        evidence = []
        score = 0

        for contact in contacts:
            if _get_attr(contact, "is_decision_maker"):
                verification_state = _get_attr(contact, "verification_state", "unverified")
                confidence = _get_attr(contact, "confidence", 0.0)

                if verification_state == "verified":
                    pts = 30
                elif verification_state == "inferred":
                    pts = 20
                else:
                    pts = 10

                score += pts
                evidence.append(EvidenceCitation(
                    source="contact",
                    source_id=_get_attr(contact, "id"),
                    excerpt=f"DM: {_get_attr(contact, 'full_name', '')} ({_get_attr(contact, 'decision_maker_role', '')}) - {verification_state}",
                    weight=confidence,
                    fact_key="decision_maker",
                ))
                break  # Only count primary DM

        return min(score, 30), evidence

    def _score_growth_indicators(
        self, profile_facts: list[dict]
    ) -> tuple[int, list[EvidenceCitation]]:
        """Score based on growth indicators in profile facts."""
        evidence = []
        score = 0
        growth_keys = {"funding", "employee_count", "revenue", "growth_rate", "expansion"}

        for fact in profile_facts:
            fact_key = fact.get("fact_key", "").lower()
            if any(gk in fact_key for gk in growth_keys):
                classification = fact.get("classification", "unknown")
                confidence = fact.get("confidence", 0.5)
                pts = int(15 * confidence) if classification == "verified" else int(10 * confidence)
                score += pts
                evidence.append(EvidenceCitation(
                    source="company_profile_fact",
                    source_id=fact.get("id", ""),
                    excerpt=f"{fact_key}: {fact.get('value_json', '')[:100]}",
                    weight=confidence,
                    fact_key=fact_key,
                ))

        return min(score, 30), evidence

    def _score_hiring_signals(
        self, company: CompanyLike, profile_facts: list[dict]
    ) -> tuple[int, list[EvidenceCitation]]:
        """Score based on hiring signals from ICP config."""
        evidence = []
        score = 0

        if not self.icp_config.hiring_signals:
            return 0, []

        hiring_keywords = [h.lower() for h in self.icp_config.hiring_signals]

        for fact in profile_facts:
            fact_key = fact.get("fact_key", "").lower()
            value = fact.get("value_json", "").lower()
            if any(kw in fact_key or kw in value for kw in hiring_keywords):
                confidence = fact.get("confidence", 0.5)
                pts = int(20 * confidence)
                score += pts
                evidence.append(EvidenceCitation(
                    source="company_profile_fact",
                    source_id=fact.get("id", ""),
                    excerpt=f"Hiring signal: {fact_key}",
                    weight=confidence,
                    fact_key=fact_key,
                ))

        return min(score, 20), evidence

    def _score_tech_compatibility(
        self, observations: list[dict], profile_facts: list[dict]
    ) -> tuple[int, list[EvidenceCitation]]:
        """Score based on tech stack compatibility."""
        evidence = []
        score = 0
        tech_keywords = {"api", "webhook", "integration", "sso", "oauth", "rest", "graphql"}

        for obs in observations:
            value_text = (obs.get("value_text") or "").lower()
            if any(kw in value_text for kw in tech_keywords):
                signal_code = obs.get("signal_code", "")
                if signal_code in self.OPERATIONAL_FIT_SIGNALS:
                    pts = 10
                    score += pts
                    evidence.append(EvidenceCitation(
                        source="observation",
                        source_id=obs.get("id", ""),
                        excerpt=value_text[:200],
                        weight=1.0,
                        fact_key=signal_code,
                    ))

        for fact in profile_facts:
            fact_key = fact.get("fact_key", "").lower()
            value = fact.get("value_json", "").lower()
            if any(kw in fact_key or kw in value for kw in tech_keywords):
                confidence = fact.get("confidence", 0.5)
                pts = int(15 * confidence)
                score += pts
                evidence.append(EvidenceCitation(
                    source="company_profile_fact",
                    source_id=fact.get("id", ""),
                    excerpt=f"Tech: {fact_key}",
                    weight=confidence,
                    fact_key=fact_key,
                ))

        return min(score, 40), evidence

    def _score_operational_scale(
        self, company: CompanyLike, profile_facts: list[dict]
    ) -> tuple[int, list[EvidenceCitation]]:
        """Score based on operational scale fit."""
        evidence = []
        score = 0

        # Check employee count from profile facts
        for fact in profile_facts:
            if fact.get("fact_key") == "employee_count":
                try:
                    count = int(fact.get("value_json", "0"))
                    icp_size = self.icp_config.company_size.lower()
                    if "1-200" in icp_size and 1 <= count <= 200:
                        score = 25
                        evidence.append(EvidenceCitation(
                            source="company_profile_fact",
                            source_id=fact.get("id", ""),
                            excerpt=f"Employee count: {count}",
                            weight=1.0,
                            fact_key="employee_count",
                        ))
                except (ValueError, TypeError):
                    pass

        return score, evidence

    async def _get_profile_facts(self, company_id: str) -> list[dict]:
        """Get latest profile facts for a company."""
        # This would query company_profile_facts table
        # For now, return empty list - to be implemented with actual DB query
        return []

    async def _persist_score(self, result: ICFScoreResult, all_evidence: dict) -> None:
        """Persist ICF score to prospect_scores table."""
        db_path = self.state.db_path
        if db_path.startswith("pg:"):
            from rflow.postgres_backend import PostgresBackend
            backend = PostgresBackend()
            conn = backend.connect_sync(db_path[3:], timeout=30.0)
            is_pg = True
        else:
            conn = sqlite3.connect(validate_sqlite_path(db_path), timeout=30.0)
            conn.row_factory = sqlite3.Row
            is_pg = False

        try:
            now = datetime.now(UTC).isoformat()
            evidence_json = json.dumps(all_evidence, ensure_ascii=False)

            if is_pg:
                cur = conn.cursor()
                cur.execute("""
                    INSERT INTO rflow.prospect_scores
                        (prospect_id, icp_fit, contactability, purchase_intent, operational_fit,
                         total_score, evidence_json, calculated_at, updated_at, environment)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (prospect_id) DO UPDATE SET
                        icp_fit = EXCLUDED.icp_fit,
                        contactability = EXCLUDED.contactability,
                        purchase_intent = EXCLUDED.purchase_intent,
                        operational_fit = EXCLUDED.operational_fit,
                        total_score = EXCLUDED.total_score,
                        evidence_json = EXCLUDED.evidence_json,
                        calculated_at = EXCLUDED.calculated_at,
                        updated_at = EXCLUDED.updated_at,
                        environment = EXCLUDED.environment
                """, (
                    result.prospect_id,
                    result.icp_fit.score,
                    result.contactability.score,
                    result.purchase_intent.score,
                    result.operational_fit.score,
                    result.total_score,
                    evidence_json,
                    result.calculated_at,
                    now,
                    result.environment,
                ))
                conn.commit()
                cur.close()
            else:
                conn.execute("""
                    INSERT INTO prospect_scores
                        (prospect_id, icp_fit, contactability, purchase_intent, operational_fit,
                         total_score, evidence_json, calculated_at, updated_at, environment)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(prospect_id) DO UPDATE SET
                        icp_fit = excluded.icp_fit,
                        contactability = excluded.contactability,
                        purchase_intent = excluded.purchase_intent,
                        operational_fit = excluded.operational_fit,
                        total_score = excluded.total_score,
                        evidence_json = excluded.evidence_json,
                        calculated_at = excluded.calculated_at,
                        updated_at = excluded.updated_at,
                        environment = excluded.environment
                """, (
                    result.prospect_id,
                    result.icp_fit.score,
                    result.contactability.score,
                    result.purchase_intent.score,
                    result.operational_fit.score,
                    result.total_score,
                    evidence_json,
                    result.calculated_at,
                    now,
                    result.environment,
                ))
                conn.commit()
        finally:
            conn.close()