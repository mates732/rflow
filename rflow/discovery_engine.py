"""Discovery Engine 2.0 — continuous, reliable company discovery pipeline.

Integrates with the existing autonomous runtime, Sales Strategy Engine,
AI Orchestrator, and database. Provides:

- ICP categories (configurable in rflow.yaml)
- Provider abstraction with consistent interface
- Geographic discovery with deduplication
- Company research and enrichment via AI Orchestrator
- Contact discovery with confidence scoring
- Deduplication and eligibility checking
- Discovery scoring (0-100, explainable)
- Autonomous discovery scheduling
- Dashboard metrics

Discovery never sends emails directly. All prospects flow through:

Discovery → Research → Qualification → Sales Strategy → Writer →
Quality Gate → Anti-Template → Outreach Ledger → Sending
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any

from rflow.ai_orchestrator import TaskType, create_orchestrator
from rflow.collectors.discover import (
    Business, DiscoveryProvider, PROVIDERS, is_junk, normalize_domain,
    run_discovery as _run_discovery, DiscoveryQuery, DiscoveryReport,
)
from rflow.config import compliance_of, load_config
from rflow.state import StateManager

logger = logging.getLogger("rflow.discovery_engine")

# ── ICP Category ────────────────────────────────────────────────────────


@dataclass
class ICPCategory:
    id: str
    name: str
    search_terms: list[str]
    priority: str  # high, medium, low
    appointment_relevant: bool
    phone_relevant: bool


@dataclass
class DiscoveryConfig:
    daily_target: int = 20
    max_companies_per_run: int = 50
    max_queries_per_run: int = 30
    provider_rate_limit_per_minute: int = 10
    search_concurrency: int = 2
    retry_backoff_base_seconds: int = 2
    max_retry_attempts: int = 3
    provider_circuit_breaker_threshold: int = 3
    discovery_budget_usd: float = 5.0
    dedupe_radius_km: int = 10
    exclude_test_records: bool = True
    exclude_demo_records: bool = True
    exclude_suppressed: bool = True
    require_contact_confidence: str = "uncertain"


def load_icp_categories(config) -> list[ICPCategory]:
    """Load ICP categories from rflow.yaml config."""
    categories = []
    raw = getattr(config.icp, "categories", None) or []
    for item in raw:
        categories.append(ICPCategory(
            id=item.get("id", ""),
            name=item.get("name", ""),
            search_terms=list(item.get("search_terms", [])),
            priority=item.get("priority", "medium"),
            appointment_relevant=bool(item.get("appointment_relevant", True)),
            phone_relevant=bool(item.get("phone_relevant", True)),
        ))
    return categories


def load_discovery_config(config) -> DiscoveryConfig:
    """Load discovery settings from rflow.yaml config."""
    raw = getattr(config.icp, "discovery", None) or {}
    return DiscoveryConfig(
        daily_target=int(raw.get("daily_target", 20)),
        max_companies_per_run=int(raw.get("max_companies_per_run", 50)),
        max_queries_per_run=int(raw.get("max_queries_per_run", 30)),
        provider_rate_limit_per_minute=int(raw.get("provider_rate_limit_per_minute", 10)),
        search_concurrency=int(raw.get("search_concurrency", 2)),
        retry_backoff_base_seconds=int(raw.get("retry_backoff_base_seconds", 2)),
        max_retry_attempts=int(raw.get("max_retry_attempts", 3)),
        provider_circuit_breaker_threshold=int(raw.get("provider_circuit_breaker_threshold", 3)),
        discovery_budget_usd=float(raw.get("discovery_budget_usd", 5.0)),
        dedupe_radius_km=int(raw.get("dedupe_radius_km", 10)),
        exclude_test_records=bool(raw.get("exclude_test_records", True)),
        exclude_demo_records=bool(raw.get("exclude_demo_records", True)),
        exclude_suppressed=bool(raw.get("exclude_suppressed", True)),
        require_contact_confidence=str(raw.get("require_contact_confidence", "uncertain")),
    )


# ── Discovery Coverage Record ───────────────────────────────────────────


@dataclass
class DiscoveryCoverage:
    category: str
    location: str
    provider: str
    search_query: str
    search_timestamp: str
    result_count: int = 0
    new_companies: int = 0
    provider_error: str | None = None


# ── Prospect Score ──────────────────────────────────────────────────────


@dataclass
class ProspectScore:
    company_id: str
    icp_fit: float  # 0-100
    appointment_relevance: float  # 0-100
    contact_availability: float  # 0-100
    website_quality: float  # 0-100
    communication_relevance: float  # 0-100
    evidence_confidence: float  # 0-100
    total: float  # 0-100, weighted sum
    breakdown: dict[str, str]  # human-readable explanations

    def to_dict(self) -> dict:
        return {
            "company_id": self.company_id,
            "icp_fit": self.icp_fit,
            "appointment_relevance": self.appointment_relevance,
            "contact_availability": self.contact_availability,
            "website_quality": self.website_quality,
            "communication_relevance": self.communication_relevance,
            "evidence_confidence": self.evidence_confidence,
            "total": self.total,
            "breakdown": self.breakdown,
        }


def score_prospect(
    company: dict,
    category: ICPCategory | None,
    has_website: bool,
    has_phone: bool,
    has_email: bool,
    contact_confidence: str,
    evidence_count: int,
) -> ProspectScore:
    """Deterministic prospect score (0-100) from available evidence.

    Score is explainable — every dimension has a human-readable breakdown.
    A high ICP score does NOT prove the company has an operational problem;
    it only says the company matches the target profile.
    """
    weights = {
        "icp_fit": 0.25,
        "appointment_relevance": 0.20,
        "contact_availability": 0.20,
        "website_quality": 0.15,
        "communication_relevance": 0.10,
        "evidence_confidence": 0.10,
    }

    # ICP fit
    icp_fit = 50.0
    if category:
        icp_fit = 75.0 if category.priority == "high" else (
            60.0 if category.priority == "medium" else 40.0)
        if has_website:
            icp_fit = min(100.0, icp_fit + 10.0)
        if category.appointment_relevant:
            icp_fit = min(100.0, icp_fit + 5.0)

    # Appointment relevance
    appointment_relevance = 30.0
    if category and category.appointment_relevant:
        appointment_relevance = 80.0
    if has_phone:
        appointment_relevance = min(100.0, appointment_relevance + 10.0)

    # Contact availability
    contact_availability = 0.0
    if has_email:
        contact_availability = 90.0 if contact_confidence == "verified" else (
            70.0 if contact_confidence == "publicly_listed" else 40.0)
    elif has_phone:
        contact_availability = 50.0

    # Website quality
    website_quality = 20.0
    if has_website:
        website_quality = 60.0
        if evidence_count > 0:
            website_quality = min(100.0, website_quality + 20.0)

    # Communication relevance
    communication_relevance = 40.0
    if category and category.phone_relevant and has_phone:
        communication_relevance = min(100.0, communication_relevance + 30.0)

    # Evidence confidence
    evidence_confidence = 30.0
    if evidence_count >= 3:
        evidence_confidence = 80.0
    elif evidence_count >= 1:
        evidence_confidence = 60.0

    total = (
        icp_fit * weights["icp_fit"] +
        appointment_relevance * weights["appointment_relevance"] +
        contact_availability * weights["contact_availability"] +
        website_quality * weights["website_quality"] +
        communication_relevance * weights["communication_relevance"] +
        evidence_confidence * weights["evidence_confidence"]
    )

    breakdown = {
        "icp_fit": f"ICP fit: {icp_fit:.0f}/100 — "
                   f"{'matches high-priority category' if icp_fit >= 75 else 'partial match'}",
        "appointment_relevance": f"Appointment relevance: {appointment_relevance:.0f}/100 — "
                                 f"{'appointment-based business' if appointment_relevance >= 80 else 'lower appointment relevance'}",
        "contact_availability": f"Contact availability: {contact_availability:.0f}/100 — "
                                f"{has_email and 'has email' or ''} "
                                f"{has_phone and 'has phone' or ''}",
        "website_quality": f"Website quality: {website_quality:.0f}/100 — "
                           f"{'has website with evidence' if has_website else 'no website or limited evidence'}",
        "communication_relevance": f"Communication relevance: {communication_relevance:.0f}/100 — "
                                   f"{'phone-based communication likely' if communication_relevance >= 70 else 'lower communication relevance'}",
        "evidence_confidence": f"Evidence confidence: {evidence_confidence:.0f}/100 — "
                               f"{evidence_count} verified facts",
    }

    return ProspectScore(
        company_id=company.get("id", ""),
        icp_fit=round(icp_fit, 1),
        appointment_relevance=round(appointment_relevance, 1),
        contact_availability=round(contact_availability, 1),
        website_quality=round(website_quality, 1),
        communication_relevance=round(communication_relevance, 1),
        evidence_confidence=round(evidence_confidence, 1),
        total=round(total, 1),
        breakdown=breakdown,
    )


# ── Discovery Engine ──────────────────────────────────────────────────


class DiscoveryEngine:
    """Orchestrates continuous company discovery.

    Wraps existing providers, adds ICP categories, geographic rotation,
    deduplication, eligibility scoring, and autonomous scheduling.
    """

    def __init__(self, state: StateManager, config, orchestrator=None):
        self.state = state
        self.config = config
        self.categories = load_icp_categories(config)
        self.discovery_cfg = load_discovery_config(config)
        self.orchestrator = orchestrator or create_orchestrator(
            None, state, config)  # Brain attached later by caller

        # Provider health cache
        self._provider_health: dict[str, str] = {}
        self._health_checked_at: float = 0.0

        # In-memory dedup for this run
        self._seen_domains: set[str] = set()
        self._seen_emails: set[str] = set()

    # ── Provider health ─────────────────────────────────────────────

    async def get_provider_health(self, force: bool = False) -> dict[str, str]:
        """Return health status for all configured providers."""
        now = time.time()
        if not force and self._provider_health and \
           now - self._health_checked_at < 300:
            return dict(self._provider_health)

        health = {}
        for key, provider in PROVIDERS.items():
            health[key] = provider.health()
        self._provider_health = health
        self._health_checked_at = now
        return health

    def get_available_providers(self) -> list[str]:
        """Return provider keys that are configured and healthy/degraded."""
        from rflow.config import load_env
        env = load_env().model_dump()
        available = []
        for key, provider in PROVIDERS.items():
            if provider.configured(env):
                available.append(key)
        return available

    # ── ICP category search queries ─────────────────────────────────

    def build_category_queries(
        self,
        category: ICPCategory,
        location: str,
        limit_per_term: int = 10,
    ) -> list[DiscoveryQuery]:
        """Build discovery queries for one ICP category and location."""
        queries = []
        for term in category.search_terms:
            queries.append(DiscoveryQuery(
                term=term,
                location=location,
                limit=limit_per_term,
                depth=30,
                preset="",
                country_code="CZ",
                language_code="cs",
            ))
        return queries

    # ── Run one discovery cycle ─────────────────────────────────────

    async def run_discovery_cycle(
        self,
        locations: list[str] | None = None,
        max_companies: int | None = None,
    ) -> dict[str, Any]:
        """Run one discovery cycle across categories and locations.

        Returns a summary dict with coverage, scores, and metrics.
        """
        if locations is None:
            locations = list(getattr(self.config.icp, "geography", []) or ["Praha, Czech Republic"])

        max_companies = max_companies or self.discovery_cfg.max_companies_per_run

        # Get available providers
        env = {}  # loaded by caller via load_env()
        available = self.get_available_providers()
        if not available:
            return {
                "error": "no discovery providers configured",
                "provider_health": await self.get_provider_health(),
            }

        # Build queries across categories × locations × providers
        all_queries: list[tuple[DiscoveryQuery, ICPCategory, str]] = []
        queries_per_category = max(1, self.discovery_cfg.max_queries_per_run
                                   // (len(self.categories) * len(locations)))

        coords = getattr(self.config.icp, "geo_coordinates", {}) or {}

        for location in locations:
            for category in self.categories:
                for term in category.search_terms:
                    if len(all_queries) >= self.discovery_cfg.max_queries_per_run:
                        break
                    all_queries.append((
                        DiscoveryQuery(
                            term=term,
                            location=location,
                            limit=queries_per_category,
                            depth=30,
                            preset="",
                            country_code="CZ",
                            language_code="cs",
                            coordinate=coords.get(location, ""),
                        ),
                        category,
                        location,
                    ))

        coverage: list[DiscoveryCoverage] = []
        discovered_companies: list[dict] = []
        provider_errors: dict[str, int] = {}

        # Use the first available provider (OSM by default since it's free)
        provider_key = available[0]
        provider = PROVIDERS[provider_key]

        for query, category, location in all_queries:
            # Check provider health — skip unhealthy providers
            health = await self.get_provider_health()
            if health.get(provider_key) == "unhealthy":
                provider_errors[provider_key] = provider_errors.get(provider_key, 0) + 1
                continue

            try:
                from rflow.config import load_env
                env = load_env().model_dump()
                async with __import__("httpx").AsyncClient(timeout=__import__("rflow.collectors.discover", fromlist=["TIMEOUT"]).TIMEOUT) as client:
                    results = await provider.fetch(client, env, query)
                provider.record_success()
            except Exception as e:
                provider.record_failure(str(e))
                provider_errors[provider_key] = provider_errors.get(provider_key, 0) + 1
                coverage.append(DiscoveryCoverage(
                    category=category.id,
                    location=location,
                    provider=provider_key,
                    search_query=query.keyword(),
                    search_timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    result_count=0,
                    provider_error=str(e),
                ))
                continue

            coverage.append(DiscoveryCoverage(
                category=category.id,
                location=location,
                provider=provider_key,
                search_query=query.keyword(),
                search_timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                result_count=len(results),
            ))

            for biz in results:
                if len(discovered_companies) >= max_companies:
                    break

                domain = normalize_domain(biz.domain or biz.website or "")
                if not domain or is_junk(domain, biz.name):
                    continue
                if domain in self._seen_domains:
                    continue
                self._seen_domains.add(domain)

                # Check dedup against existing records
                existing = await self.state.get_company_by_domain(domain)
                if existing:
                    continue  # already known

                discovered_companies.append({
                    "name": biz.name,
                    "domain": domain,
                    "website": biz.website or "",
                    "phone": biz.phone or "",
                    "address": biz.address or "",
                    "city": biz.location or location,
                    "category": biz.category or category.id,
                    "category_name": category.name,
                    "priority": category.priority,
                    "source": f"discover:{provider_key}",
                    "source_url": biz.source_url or "",
                    "external_id": biz.external_id or "",
                    "has_website": bool(biz.website),
                    "has_phone": bool(biz.phone),
                    "has_email": False,  # emails found in research stage
                    "contact_confidence": "uncertain",
                    "evidence_count": 0,
                    "discovered_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                })

        # Score all discovered companies
        scored = []
        for company in discovered_companies:
            category = next((c for c in self.categories if c.id == company["category"]), None)
            score = score_prospect(
                company, category,
                has_website=company["has_website"],
                has_phone=bool(company["has_phone"]),
                has_email=company["has_email"],
                contact_confidence=company["contact_confidence"],
                evidence_count=company["evidence_count"],
            )
            scored.append({
                **company,
                "score": score.to_dict(),
            })

        # Sort by score descending
        scored.sort(key=lambda x: x["score"]["total"], reverse=True)

        return {
            "provider": provider_key,
            "provider_health": await self.get_provider_health(),
            "provider_errors": provider_errors,
            "coverage": [c.__dict__ for c in coverage],
            "discovered": scored,
            "total_discovered": len(scored),
            "eligible_count": len([s for s in scored if s["score"]["total"] >= 60]),
        }

    # ── Research and enrich via AI Orchestrator ──────────────────────

    async def research_company(
        self,
        company: dict,
    ) -> dict[str, Any]:
        """Research a company using the AI Orchestrator.

        Analyzes website content and extracts verified facts.
        Only stores facts supported by evidence.
        """
        if not self.orchestrator:
            return {"error": "orchestrator not available"}

        prompt = f"""Analyze this company for B2B virtual receptionist outreach.

COMPANY:
- Name: {company.get('name', '')}
- Website: {company.get('website', '')}
- Domain: {company.get('domain', '')}
- Category: {company.get('category', '')}
- Location: {company.get('city', '')}

Return ONLY a JSON object with these exact fields:
{{
  "business_type": "specific business type from evidence",
  "services": ["list of services mentioned on website"],
  "appointment_relevant": true/false,
  "communication_channels": ["phone", "email", "contact_form", ...],
  "opening_hours": "hours if mentioned, else unknown",
  "communication_bottlenecks": ["likely bottlenecks based on business type"],
  "recommended_scenario": "one of: missed_calls, appointments, availability_24_7, repetitive_questions, sales_opportunities",
  "evidence": ["specific facts from website supporting recommendations"],
  "claims_to_avoid": ["unsupported claims"],
  "missing_information": ["facts not available from website"],
  "requires_manual_review": true/false
}}

Respond with valid JSON only."""

        result = await self.orchestrator.think_json(
            prompt=prompt,
            agent="discovery_research",
            task="company_analysis",
            task_type=TaskType.COMPANY_ANALYSIS,
        )

        if not result.success:
            return {"error": result.error or "research failed"}

        data = result.structured or {}
        data["researched_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        data["company_id"] = company.get("id", "")
        return data

    # ── Save discovered company ──────────────────────────────────────

    async def save_discovered_company(
        self,
        company: dict,
        score: ProspectScore,
    ) -> str | None:
        """Save a discovered company to the database.

        Returns company_id if saved, None if skipped (dedup/suppression).
        """
        domain = company.get("domain", "")
        if not domain:
            return None

        # Dedup check
        existing = await self.state.get_company_by_domain(domain)
        if existing:
            return None

        # Check suppression
        from rflow.gate import do_not_contact_domain_match
        from rflow.config import load_env
        env = load_env().model_dump()
        do_not_contact = live_do_not_contact(self.config)
        if do_not_contact_domain_match(domain, do_not_contact):
            return None

        # Save company
        from rflow.models.company import Company
        company_obj = Company(
            name=company.get("name", ""),
            domain=domain,
            website=company.get("website", ""),
            phone=company.get("phone", ""),
            description=company.get("category", ""),
            industry=company.get("category", ""),
            location=company.get("city", ""),
            source=company.get("source", "discover:osm"),
            source_url=company.get("source_url", ""),
            external_id=company.get("external_id", ""),
            environment="production",
        )
        company_id = await self.state.add_company(company_obj)

        # Save score
        await self._save_score(company_id, score)

        # Save discovery coverage
        await self._save_coverage(company_id, company, score)

        return company_id

    async def _save_score(self, company_id: str, score: ProspectScore) -> None:
        import sqlite3
        try:
            conn = sqlite3.connect(self.state.db_path if hasattr(self.state, "db_path") else "/opt/rflow/data/rflow.db")
            cursor = conn.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS discovery_scores (
                    id TEXT PRIMARY KEY,
                    company_id TEXT NOT NULL,
                    icp_fit REAL NOT NULL,
                    appointment_relevance REAL NOT NULL,
                    contact_availability REAL NOT NULL,
                    website_quality REAL NOT NULL,
                    communication_relevance REAL NOT NULL,
                    evidence_confidence REAL NOT NULL,
                    total_score REAL NOT NULL,
                    breakdown_json TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    environment TEXT DEFAULT 'production'
                )
            """)
            cursor.execute(
                """INSERT OR REPLACE INTO discovery_scores
                   (id, company_id, icp_fit, appointment_relevance,
                    contact_availability, website_quality,
                    communication_relevance, evidence_confidence,
                    total_score, breakdown_json, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'production')""",
                (
                    f"ds_{company_id}",
                    company_id,
                    score.icp_fit,
                    score.appointment_relevance,
                    score.contact_availability,
                    score.website_quality,
                    score.communication_relevance,
                    score.evidence_confidence,
                    score.total,
                    json.dumps(score.breakdown),
                ),
            )
            conn.commit()
            conn.close()
        except Exception as e:
            logger.warning(f"Could not save discovery score: {e}")

    async def _save_coverage(self, company_id: str, company: dict, score: ProspectScore) -> None:
        import sqlite3
        try:
            conn = sqlite3.connect(self.state.db_path if hasattr(self.state, "db_path") else "/opt/rflow/data/rflow.db")
            cursor = conn.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS discovery_coverage (
                    id TEXT PRIMARY KEY,
                    company_id TEXT NOT NULL,
                    category TEXT NOT NULL,
                    location TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    search_query TEXT NOT NULL,
                    search_timestamp TEXT NOT NULL,
                    result_count INTEGER DEFAULT 0,
                    new_companies INTEGER DEFAULT 0,
                    provider_error TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    environment TEXT DEFAULT 'production'
                )
            """)
            cursor.execute(
                """INSERT INTO discovery_coverage
                   (id, company_id, category, location, provider,
                    search_query, search_timestamp, result_count,
                    new_companies, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'production')""",
                (
                    f"dc_{company_id}",
                    company_id,
                    company.get("category", ""),
                    company.get("city", ""),
                    company.get("source", "discover:osm"),
                    f"{company.get('category', '')} {company.get('city', '')}",
                    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    1,
                    1,
                ),
            )
            conn.commit()
            conn.close()
        except Exception as e:
            logger.warning(f"Could not save discovery coverage: {e}")

    # ── Dashboard metrics ───────────────────────────────────────────

    async def get_dashboard_metrics(self) -> dict[str, Any]:
        """Return discovery metrics for the dashboard."""
        import sqlite3
        try:
            conn = sqlite3.connect(self.state.db_path if hasattr(self.state, "db_path") else "/opt/rflow/data/rflow.db")
            cursor = conn.cursor()

            # Companies discovered today
            today = time.strftime("%Y-%m-%d", time.gmtime())
            cursor.execute(
                "SELECT COUNT(*) FROM discovery_coverage "
                "WHERE date(search_timestamp) = date(?) AND environment='production'",
                (today,))
            discovered_today = cursor.fetchone()[0]

            # Eligible prospects (score >= 60)
            cursor.execute(
                "SELECT COUNT(*) FROM discovery_scores "
                "WHERE total_score >= 60 AND environment='production'")
            eligible = cursor.fetchone()[0]

            # Average ICP score
            cursor.execute(
                "SELECT AVG(total_score) FROM discovery_scores WHERE environment='production'")
            avg_score = cursor.fetchone()[0] or 0.0

            # Provider health
            health = await self.get_provider_health()

            return {
                "discovered_today": discovered_today,
                "eligible_prospects": eligible,
                "average_score": round(avg_score, 1),
                "provider_health": health,
                "categories": len(self.categories),
            }
        except Exception as e:
            logger.warning(f"Could not get discovery metrics: {e}")
            return {
                "discovered_today": 0,
                "eligible_prospects": 0,
                "average_score": 0.0,
                "provider_health": {},
                "categories": len(self.categories),
            }


# ── Factory ─────────────────────────────────────────────────────────────


def create_discovery_engine(
    state: StateManager,
    config,
    orchestrator=None,
) -> DiscoveryEngine:
    """Create a DiscoveryEngine instance."""
    return DiscoveryEngine(state, config, orchestrator)
