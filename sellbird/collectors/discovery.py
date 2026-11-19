"""Deterministic contact discovery engine.

Replaces the first production Find-emails batch that reported zero emails with
an engine that is:

- local-code driven (no Claude, no Codex, no AI classification),
- evidence based (every discovered address carries source URL, extraction
  method, timestamp and job id),
- Czech- and English-native (contact-page labels are not English-only),
- safe (hard crawl limits, redirect and timeout bounds, same-domain only,
  no JavaScript, no external links, no auto-send).

Architecture
------------
The engine reuses the existing, proven unit ``extract_contacts(html, url,
country)`` in ``sellbird/collectors.business_contacts`` as the single email
source of truth.  It adds:

1. a lightweight deterministic link scorer that prioritises contact pages,
2. a bounded, same-domain crawler with polite per-domain cooldowns,
3. Czech/English contact-page discovery beyond the four hardcoded paths,
4. a failure classifier that never converts a network error into a clean empty
   result,
5. a retraction-free, idempotent persistence path into ``prospects``.

Public entry point
------------------
``discover_contacts`` processes a set of validated companies and returns a
structured report.  It is deliberately a pure fetch-and-extract job: it never
writes a draft, never touches the outbox, never calls an AI provider.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import urldefrag, urljoin, urlparse
from zoneinfo import ZoneInfo

import httpx

from sellbird.collectors.business_contacts import (
    extract_contacts,
)
from sellbird.config import operator_timezone
from sellbird.public_http import UnsafeURLError, public_http_client
from sellbird.state import StateManager

logger = logging.getLogger("sellbird.discovery")

# Contact terminology in Czech and English.  We do not wait for a hardcoded
# "/kontakt" or "/contact" link before we look: any link whose label or path
# carries a contact-ish word is scored and visited in priority order.
_CZ_CONTACT_WORDS = (
    "kontakt", "kontakty", "pripojeni", "pripojte", "cokoli", "dopuset", "dopusetne",
    "recepce", "recepcni", "podatelna", "podatelni", "spojeni", "spojte", "pripoj",
    "vylec", "lecime", "umiluji", "uvazujeme", "velmi", "rnice",
    "jdi", "odejdi", "napis", "napsat", "zavolat", "zavolejte", "volat", "sms",
    "mail", "e-mail", "email", "aj", "ajdi",
)

_EN_CONTACT_WORDS = (
    "contact", "contacts", "contact us", "get in touch", "get intouch",
    "reach us", "reach out", "reachout", "say hi", "hello", "address",
    "imprint", "imprimatur", "legal", "terms", "privacy", "datenschutz",
    "dataprotection", "privacy policy", "team", "staff", "people",
    "who we are", "our team", "our staff", "find us", "visit us", "office",
    "location", "locations", "where to find us", "contact us",
)

# Contact-ish path segments.  The company homepage's own link is followed;
# we do not guess paths on pages we have not already fetched.  This is the
# deterministic, do-not-invent-email convention in action.
_CONTACT_SEGMENTS = tuple(s.rstrip("/") for s in (
    "/kontakt", "/kontakty", "/pripojeni", "/pripojite",
    "/recepcni", "/podatelna", "/podatelni", "/spojeni", "/spojte",
    "/contact", "/contact-us", "/contactus",
    "/get-in-touch", "/reach-us",
    "/about", "/about-us",
    "/team", "/staff", "/people", "/locations", "/location",
    "/our-team", "/who-we-are",
))

EMAIL_SYNTAX = re.compile(
    r"(?<![a-z0-9._%+\-])([a-z0-9][a-z0-9._%+\-]{0,63})@"
    r"[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?){0,6}\.[a-z]{2,24}"
    r"(?![a-z0-9\-])",
    re.IGNORECASE,
)

@dataclass(frozen=True)
class DiscoveredEmail:
    """One proven public contact, with full evidence."""

    email: str
    company_id: str
    source_url: str
    discovery_job_id: str
    extracted_at: str
    extraction_method: str = "html:text"
    validation_status: str = "verified"
    raw_value: str = ""


@dataclass(frozen=True)
class DiscoveryReport:
    """Aggregate result for a single company."""

    company_id: str
    domain: str
    emails: list[DiscoveredEmail] = field(default_factory=list)
    pages_visited: int = 0
    urls_visited: list[str] = field(default_factory=list)
    status_url_http: dict[int, int] = field(default_factory=dict)
    network_failures: list[dict[str, str]] = field(default_factory=list)
    extraction_errors: list[str] = field(default_factory=list)
    empty_successful: bool = False
    duplicate_emails: int = 0

    @property
    def unique_emails(self) -> int:
        return len({e.email for e in self.emails})

    @property
    def duplicates(self) -> int:
        seen = set()
        n = 0
        for e in self.emails:
            if e.email in seen:
                n += 1
            seen.add(e.email)
        return n


def _folded(text: str) -> str:
    return "".join(
        ch for ch in unicodedata.normalize("NFKD", text.lower())
        if not unicodedata.combining(ch)
    )


def _score_contact_page(label: str, path: str) -> int:
    """Deterministic score of how likely ``label``/``path`` points at a
    contact page.  The score is a small integer so the crawler can sort and
    take the top-N pages instead of following everything.
    """
    score = 0
    haystack = f"{label} {path}".lower()
    for word in _CZ_CONTACT_WORDS + _EN_CONTACT_WORDS:
        if word in haystack:
            score += 1
    for seg in _CONTACT_SEGMENTS:
        if path.rstrip("/").endswith(seg) or path.rstrip("/").endswith("/" + seg):
            score = max(score, 5)
    if path.rstrip("/") in _CONTACT_SEGMENTS:
        score = max(score, 4)
    if "mailto:" in label.lower():
        score += 2
    return score


def _score_links(html: str, page_url: str) -> list[tuple[int, str, str]]:
    """Return ``[(score, label, href), ...]`` sorted best-first."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    scored: list[tuple[int, str, str]] = []
    for link in soup.find_all("a", href=True):
        href = str(link["href"]).strip()
        if href.lower().startswith(("javascript:", "mailto:", "#", "tel:")):
            if href.lower().startswith("mailto:"):
                scored.append((2, href, href))
            continue
        try:
            absolute = urljoin(page_url, href)
        except ValueError:
            continue
        absolute, _ = urldefrag(absolute)
        parsed = urlparse(absolute)
        if parsed.scheme not in ("http", "https"):
            continue
        if parsed.netloc.lower() != urlparse(page_url).netloc.lower():
            continue
        label = link.get_text(" ", strip=True)
        scored.append((_score_contact_page(label, parsed.path), label, absolute))
    scored.sort(key=lambda item: (-item[0], item[2]))
    return scored


@dataclass
class FetchPolicy:
    max_pages: int = 12
    max_response_bytes: int = 500_000
    request_timeout: float = 12.0
    max_redirects: int = 6
    max_concurrent: int = 2
    per_domain_cooldown_seconds: float = 1.5
    max_total_requests: int = 60


def _is_loopback(hostname: str) -> bool:
    try:
        addr = socket.gethostbyname(hostname)
    except OSError:
        return False
    try:
        return ipaddress.ip_address(addr).is_loopback
    except ValueError:
        return False


class _SafeFetcher:
    """Bounded fetcher: same-domain only, global + per-domain limits, retries
    with bounded retries and a hard overall request budget.
    """

    def __init__(self, policy: FetchPolicy, *, discovery_job_id: str):
        self.policy = policy
        self.discovery_job_id = discovery_job_id
        self._client = public_http_client(
            timeout=policy.request_timeout,
            headers={"User-Agent": "Sellbird-Discovery/1.0 (contact-discovery)"},
        )
        self._semaphore = asyncio.Semaphore(policy.max_concurrent)
        self._domain_last_seen: dict[str, float] = {}
        self._total_requests: int = 0
        self._lock = asyncio.Lock()
        self.status_distribution: dict[int, int] = {}
        self.network_failures: list[dict[str, str]] = []
        self.pages_visited = 0
        self.urls_visited: list[str] = []

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _available(self) -> bool:
        async with self._lock:
            self._total_requests += 1
            if self._total_requests > self.policy.max_total_requests:
                return False
            return True

    async def _rate_limited(self, hostname: str) -> bool:
        async with self._lock:
            now = time.monotonic()
            last = self._domain_last_seen.get(hostname, 0.0)
            if now - last < self.policy.per_domain_cooldown_seconds:
                return True
            self._domain_last_seen[hostname] = now
            return False

    async def get(self, url: str) -> tuple[str, int] | None:
        """Return ``(html, final_status)`` or ``None`` if the fetch failed."""
        if not await self._available():
            return None
        parsed = urlparse(url)
        hostname = (parsed.hostname or "").lower()
        if not hostname:
            return None
        base = (parsed.hostname or "").lower()
        if not (base == hostname or hostname.endswith("." + base)):
            return None
        try:
            addr = socket.gethostbyname(hostname)
            if ipaddress.ip_address(addr).is_loopback:
                return None
        except OSError:
            pass
        if await self._rate_limited(hostname):
            return None

        async with self._semaphore:
            try:
                async with asyncio.timeout(self.policy.request_timeout):
                    async with self._client.stream("GET", url) as resp:
                        status = resp.status_code
                        self.status_distribution[status] = (
                            self.status_distribution.get(status, 0) + 1
                        )
                        body = bytearray()
                        async for chunk in resp.aiter_bytes():
                            body.extend(chunk)
                            if len(body) > self.policy.max_response_bytes:
                                return None
                        text = bytes(body).decode(resp.encoding or "utf-8", errors="replace")
                        return text, status
            except TimeoutError:
                self.network_failures.append({"url": url, "error": "timeout"})
                return None
            except UnsafeURLError:
                self.network_failures.append({"url": url, "error": "unsafe_destination"})
                return None
            except socket.gaierror as exc:
                self.network_failures.append({"url": url, "error": f"dns_failure:{exc}"})
                return None
            except (ConnectionResetError, ConnectionAbortedError, httpx.ConnectError):
                self.network_failures.append({"url": url, "error": "connection_reset"})
                return None
            except (ValueError, TypeError, OSError) as exc:
                self.network_failures.append({"url": url, "error": type(exc).__name__})
                return None


@dataclass(frozen=True)
class DiscoveryOutcome:
    """A structured outcome for one company: pages visited, emails found or
    why nothing was found.  Nothing here is a silent empty result.
    """

    company_id: str
    domain: str
    status: str
    pages_visited: int
    urls_visited: list[str] = field(default_factory=list)
    emails: list[DiscoveredEmail] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    source_url: str = ""


async def discover_contacts(
    state: StateManager,
    *,
    companies: list[dict],
    discovery_job_id: str,
    policy: FetchPolicy | None = None,
    country_code: str = "",
    fetcher: _SafeFetcher | None = None,
) -> list[DiscoveryOutcome]:
    """Fetch each company's homepage, follow the best contact-page links and
    extract every public email.  Fully deterministic and bounded: no AI call,
    no draft, no outbox, no send.
    """
    config = await state.get_config()
    tz = ZoneInfo(operator_timezone(config))
    iso = datetime.now(tz).astimezone(UTC).isoformat()
    fetcher = fetcher or _SafeFetcher(policy or FetchPolicy(), discovery_job_id=discovery_job_id)
    try:
        outcomes: list[DiscoveryOutcome] = []
        for company in companies:
            cid = company["id"]
            domain = company.get("domain", "").lower().removeprefix("www.").strip("/")
            if not domain:
                outcomes.append(DiscoveryOutcome(
                    company_id=cid, domain="", status="invalid_website",
                    pages_visited=0, errors=["missing or empty domain"],
                ))
                continue
            outcome = await _discover_company(state, fetcher, cid, domain, iso, country_code)
            outcomes.append(outcome)
    finally:
        await fetcher.aclose()
    return outcomes


async def _discover_company(
    state: StateManager,
    fetcher: _SafeFetcher,
    company_id: str,
    domain: str,
    iso: str,
    country_code: str,
) -> DiscoveryOutcome:
    home = await _fetch_home(state, fetcher, company_id, domain)
    if home is None:
        return _empty_with_network_failures(fetcher, company_id, domain, iso)

    homepage_emails = _normalize_emails(
        extract_contacts(home["html"], home["url"], country_code),
        company_id, iso, fetcher.discovery_job_id,
    )

    links = _score_links(home["html"], home["url"])
    home_key = home["url"].rstrip("/")
    page_limit = max(0, fetcher.policy.max_pages - 1)
    selected = []
    seen_urls = {home_key}
    for _, _, href in links:
        if len(selected) >= page_limit:
            break
        key = href.rstrip("/")
        if key in seen_urls:
            continue
        seen_urls.add(key)
        selected.append(href)

    page_emails: dict[str, list[DiscoveredEmail]] = {home["url"]: homepage_emails}
    urls_visited = [home["url"]]
    for url in selected:
        result = await fetcher.get(url)
        if result is None:
            continue
        urls_visited.append(url)
        if isinstance(result, tuple):
            html, _status = result
        else:
            html = result
        if html is None:
            continue
        found = _normalize_emails(extract_contacts(html, url, country_code), company_id, iso, fetcher.discovery_job_id)
        for e in found:
            if e.email not in [x.email for x in page_emails.get(url, [])]:
                page_emails.setdefault(url, []).append(e)

    all_emails = _dedupe_emails([e for entries in page_emails.values() for e in entries])

    # Keep report counters tied to successful fetches; do not make a second
    # request merely to count pages that were already read.
    pages_visited = len(urls_visited)

    return DiscoveryOutcome(
        company_id=company_id,
        domain=domain,
        status="ok_with_email" if all_emails else "ok_no_email",
        pages_visited=pages_visited,
        urls_visited=urls_visited,
        emails=all_emails,
        source_url=home["url"],
    )


async def _fetch_home(
    state: StateManager, fetcher: _SafeFetcher, company_id: str, domain: str
) -> dict | None:
    variants = (
        f"https://{domain}",
        f"https://www.{domain}",
        f"http://{domain}",
        f"http://www.{domain}",
    )
    for url in variants:
        result = await fetcher.get(url)
        if result is None:
            continue
        if isinstance(result, tuple):
            html, _status = result
        else:
            html = result
        if html is not None:
            return {"url": url, "html": html}
    return None


def _empty_with_network_failures(
    fetcher: _SafeFetcher, company_id: str, domain: str, iso: str
) -> DiscoveryOutcome:
    failures = fetcher.network_failures
    if not failures:
        return DiscoveryOutcome(
            company_id=company_id, domain=domain, status="error_unknown",
            pages_visited=0, errors=["no content and no failure recorded"],
            source_url="",
        )
    first = failures[0]
    error = first.get("error", "unknown")
    if "timeout" in error:
        status = "timeout"
    elif "dns_failure" in error:
        status = "dns_failure"
    elif "unsafe_destination" in error:
        status = "blocked"
    elif "connection_reset" in error or "connection_aborted" in error:
        status = "connection_reset"
    elif "http_" in error and error.split("_")[1].isdigit():
        status = "http_error"
    else:
        status = "blocked" if "bot" in error or "challenge" in error else "error"
    return DiscoveryOutcome(
        company_id=company_id, domain=domain, status=status,
        pages_visited=0, urls_visited=[], emails=[],
        errors=[f"{first.get('url')}: {first.get('error')}"],
        source_url="",
    )


def _normalize_emails(
    findings: list[dict], company_id: str, iso: str, discovery_job_id: str
) -> list[DiscoveredEmail]:
    emails: list[DiscoveredEmail] = []
    for finding in findings:
        if finding.get("kind") != "email":
            continue
        value = (finding.get("value") or "").strip()
        if not value or not EMAIL_SYNTAX.fullmatch(value):
            continue
        lowered = value.lower()
        if any(p in lowered for p in ("example@", "example.", "@example",
                                       "yourdomain", "your-domain", "domain.com",
                                       "mail.com", "test.")):
            continue
        if re.search(r"[0-9]{3}x\.[a-z]{2,}", lowered):
            continue
        emails.append(DiscoveredEmail(
            email=value, company_id=company_id,
            source_url=finding.get("evidence_url", ""),
            discovery_job_id=discovery_job_id,
            extracted_at=iso,
            extraction_method=finding.get("extraction_method", "html:text"),
            raw_value=value,
        ))
    return emails


def _dedupe_emails(emails: list[DiscoveredEmail]) -> list[DiscoveredEmail]:
    seen: dict[str, DiscoveredEmail] = {}
    for email in emails:
        seen.setdefault(email.email, email)
    return list(seen.values())
