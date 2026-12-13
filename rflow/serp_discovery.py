"""SERP Discovery Module — Provider-independent search for public web research.

This module provides a configurable provider architecture for future public-web
research. It does NOT make paid requests or require API credentials during this
phase. It is designed to be ready to accept a provider later without redesign.

Search results are treated as EVIDENCE CANDIDATES, not verified facts.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Any
from urllib.parse import quote_plus


class SerpProvider(str, Enum):
    """Supported SERP providers."""

    SERPER = "serper"
    TINYFISH = "tinyfish"
    MOCK = "mock"  # For testing without API keys


@dataclass
class SearchResult:
    """A single search result — an evidence candidate."""

    title: str
    url: str
    snippet: str
    source: SerpProvider
    retrieved_at: datetime
    position: int
    raw_data: dict

    def to_evidence_dict(self) -> dict:
        """Convert to evidence format for decision-maker."""
        return {
            "source_type": "serp",
            "source_url": self.url,
            "source_excerpt": f"{self.title}: {self.snippet}",
            "retrieved_at": self.retrieved_at.isoformat(),
            "confidence": 0.4,  # SERP results are low confidence by default
            "notes": f"Position: {self.position}, Provider: {self.source.value}",
        }


@dataclass
class SearchQuery:
    """A structured search query for decision-maker discovery."""

    query: str
    company_name: str = ""
    domain: str = ""
    role_hints: list[str] | None = None  # e.g., ["founder", "owner", "director"]
    site_restriction: str | None = None  # e.g., "linkedin.com"
    language: str = "cs"
    max_results: int = 10

    def to_search_string(self) -> str:
        """Convert to provider search string."""
        parts = [self.query]

        if self.company_name:
            parts.append(f'"{self.company_name}"')

        if self.domain:
            parts.append(f"site:{self.domain}")

        if self.site_restriction:
            parts.append(f"site:{self.site_restriction}")

        if self.role_hints:
            role_query = " OR ".join(f'"{hint}"' for hint in self.role_hints)
            parts.append(f"({role_query})")

        return " ".join(parts)


class SerpProviderBase(ABC):
    """Abstract base class for SERP providers."""

    @property
    @abstractmethod
    def name(self) -> SerpProvider:
        """Provider name."""

    @property
    @abstractmethod
    def requires_api_key(self) -> bool:
        """Whether this provider requires an API key."""

    @abstractmethod
    async def search(self, query: SearchQuery) -> list[SearchResult]:
        """Execute a search and return results."""

    @abstractmethod
    async def health_check(self) -> bool:
        """Check if provider is available."""

    def _build_result(self, raw: dict, position: int) -> SearchResult:
        """Build a SearchResult from provider raw data."""
        return SearchResult(
            title=raw.get("title", ""),
            url=raw.get("link", raw.get("url", "")),
            snippet=raw.get("snippet", raw.get("description", "")),
            source=self.name,
            retrieved_at=datetime.now(UTC),
            position=position,
            raw_data=raw,
        )


class MockSerpProvider(SerpProviderBase):
    """Mock provider for testing without API keys."""

    @property
    def name(self) -> SerpProvider:
        return SerpProvider.MOCK

    @property
    def requires_api_key(self) -> bool:
        return False

    async def search(self, query: SearchQuery) -> list[SearchResult]:
        """Return mock results for testing."""
        # Return empty results - this is for structure testing only
        return []

    async def health_check(self) -> bool:
        return True


class SerperProvider(SerpProviderBase):
    """Serper.dev provider implementation.

    Requires SERPER_API_KEY environment variable.
    """

    def __init__(self, api_key: str | None = None):
        self._api_key = api_key
        self._base_url = "https://google.serper.dev/search"

    @property
    def name(self) -> SerpProvider:
        return SerpProvider.SERPER

    @property
    def requires_api_key(self) -> bool:
        return True

    async def search(self, query: SearchQuery) -> list[SearchResult]:
        if not self._api_key:
            raise RuntimeError("SerperProvider requires API key")

        import aiohttp

        headers = {"X-API-KEY": self._api_key, "Content-Type": "application/json"}
        payload = {
            "q": query.to_search_string(),
            "num": query.max_results,
            "hl": query.language,
        }

        async with aiohttp.ClientSession() as session:
            async with session.post(
                self._base_url, headers=headers, json=payload
            ) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"Serper API error: {resp.status}")
                data = await resp.json()

        results = []
        for i, item in enumerate(data.get("organic", [])):
            results.append(self._build_result(item, i + 1))
        return results

    async def health_check(self) -> bool:
        if not self._api_key:
            return False
        try:
            # Lightweight check - just validate key format
            return len(self._api_key) > 10
        except Exception:
            return False


class TinyFishProvider(SerpProviderBase):
    """TinyFish provider implementation.

    Requires TINYFISH_API_KEY environment variable.
    """

    def __init__(self, api_key: str | None = None):
        self._api_key = api_key
        self._base_url = "https://api.tinyfish.io/v1/search"

    @property
    def name(self) -> SerpProvider:
        return SerpProvider.TINYFISH

    @property
    def requires_api_key(self) -> bool:
        return True

    async def search(self, query: SearchQuery) -> list[SearchResult]:
        if not self._api_key:
            raise RuntimeError("TinyFishProvider requires API key")

        import aiohttp

        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}
        payload = {
            "query": query.to_search_string(),
            "limit": query.max_results,
            "language": query.language,
        }

        async with aiohttp.ClientSession() as session:
            async with session.post(
                self._base_url, headers=headers, json=payload
            ) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"TinyFish API error: {resp.status}")
                data = await resp.json()

        results = []
        for i, item in enumerate(data.get("results", [])):
            results.append(self._build_result(item, i + 1))
        return results

    async def health_check(self) -> bool:
        if not self._api_key:
            return False
        return True


class SerpDiscovery:
    """Main entry point for SERP-based decision-maker discovery.

    Uses a configurable provider. Falls back to mock provider if no
    API credentials are configured.
    """

    def __init__(self, provider: SerpProviderBase | None = None):
        self.provider = provider or MockSerpProvider()
        self._cache: dict[str, list[SearchResult]] = {}

    def set_provider(self, provider: SerpProviderBase) -> None:
        """Change the active provider."""
        self.provider = provider
        self._cache.clear()

    async def search_decision_makers(
        self,
        company_name: str,
        domain: str = "",
        role_hints: list[str] | None = None,
        additional_queries: list[str] | None = None,
    ) -> dict[str, list[SearchResult]]:
        """Search for decision-makers at a company.

        Returns results grouped by query type for operator review.
        """
        queries = self._build_queries(company_name, domain, role_hints, additional_queries)
        results = {}

        for query_type, query in queries.items():
            try:
                cache_key = f"{self.provider.name.value}:{query.to_search_string()}"
                if cache_key in self._cache:
                    results[query_type] = self._cache[cache_key]
                else:
                    search_results = await self.provider.search(query)
                    self._cache[cache_key] = search_results
                    results[query_type] = search_results
            except Exception as e:
                results[query_type] = [{"error": str(e)}]

        return results

    def _build_queries(
        self,
        company_name: str,
        domain: str,
        role_hints: list[str] | None,
        additional_queries: list[str] | None,
    ) -> dict[str, SearchQuery]:
        """Build search queries for different discovery strategies."""
        default_roles = ["founder", "owner", "director", "CEO", "managing director", "vlastník", "založil"]
        roles = role_hints or default_roles

        queries = {}

        # 1. Direct founder/owner search
        queries["founder_owner"] = SearchQuery(
            query="",
            company_name=company_name,
            domain=domain,
            role_hints=["founder", "owner", "založil", "vlastník"],
            max_results=10,
        )

        # 2. Director/management search
        queries["director_management"] = SearchQuery(
            query="",
            company_name=company_name,
            domain=domain,
            role_hints=["director", "CEO", "managing director", "ředitel", "manažer"],
            max_results=10,
        )

        # 3. LinkedIn profile search
        queries["linkedin"] = SearchQuery(
            query="",
            company_name=company_name,
            site_restriction="linkedin.com",
            role_hints=roles,
            max_results=10,
        )

        # 4. Company website team/about page
        if domain:
            queries["website_team"] = SearchQuery(
                query="team OR about OR management OR leadership",
                company_name=company_name,
                domain=domain,
                max_results=10,
            )

        # 5. Czech business registry references
        queries["czech_registry"] = SearchQuery(
            query="IČO OR obchodní rejstřík OR spisová značka",
            company_name=company_name,
            max_results=5,
        )

        # 6. Additional custom queries
        if additional_queries:
            for i, q in enumerate(additional_queries):
                queries[f"custom_{i}"] = SearchQuery(
                    query=q,
                    company_name=company_name,
                    domain=domain,
                    max_results=5,
                )

        return queries

    async def search_person(
        self,
        full_name: str,
        company_name: str = "",
        domain: str = "",
    ) -> list[SearchResult]:
        """Search for a specific person's public profiles."""
        query = SearchQuery(
            query=f'"{full_name}"',
            company_name=company_name,
            domain=domain,
            max_results=10,
        )
        return await self.provider.search(query)

    def get_cached_results(self, query_str: str) -> list[SearchResult] | None:
        """Get cached results for a query."""
        cache_key = f"{self.provider.name.value}:{query_str}"
        return self._cache.get(cache_key)

    def clear_cache(self) -> None:
        """Clear the result cache."""
        self._cache.clear()


def create_provider_from_config(config: dict[str, Any]) -> SerpProviderBase:
    """Factory function to create a provider from configuration.

    Expected config:
    {
        "provider": "serper|tinyfish|mock",
        "api_key": "..."  # optional, can also come from env
    }
    """
    provider_name = config.get("provider", "mock").lower()
    api_key = config.get("api_key")

    if provider_name == "serper":
        return SerperProvider(api_key=api_key)
    elif provider_name == "tinyfish":
        return TinyFishProvider(api_key=api_key)
    else:
        return MockSerpProvider()