"""ARES (Czech Business Registry) integration for company enrichment.

Free public API: https://ares.gov.cz/ekonomicke-subjekty-v-be/rest/ekonomicke-subjekty/{ico}
Returns legal entity data including statutory representatives.
"""

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx

from rflow.state import StateManager

logger = logging.getLogger("rflow.ares")

ARES_BASE_URL = "https://ares.gov.cz/ekonomicke-subjekty-v-be/rest/ekonomicke-subjekty"
ARES_TIMEOUT = 10.0
ARES_MAX_RETRIES = 3
ARES_BACKOFF_BASE = 1.0

# Rate limiting: be respectful to the free public API
ARES_MIN_INTERVAL = 1.0  # seconds between requests
_last_ares_call = 0.0


@dataclass
class ARESResult:
    """Parsed ARES response data."""
    ico: str
    legal_name: str | None = None
    legal_form: str | None = None
    registered_address: str | None = None
    statutory_representatives: list[dict] | None = None
    registration_status: str | None = None
    source_url: str = ""
    retrieved_at: str = ""
    raw_data: dict | None = None
    error: str | None = None


def _validate_ico(ico: str) -> bool:
    """Validate Czech IČO format (8 digits)."""
    return bool(re.fullmatch(r"\d{8}", ico))


async def _rate_limited_fetch(url: str) -> httpx.Response | None:
    """Fetch with rate limiting and retries."""
    global _last_ares_call
    
    # Rate limiting
    now = asyncio.get_event_loop().time()
    elapsed = now - _last_ares_call
    if elapsed < ARES_MIN_INTERVAL:
        await asyncio.sleep(ARES_MIN_INTERVAL - elapsed)
    
    last_error = None
    for attempt in range(ARES_MAX_RETRIES):
        _last_ares_call = asyncio.get_event_loop().time()
        try:
            async with httpx.AsyncClient(timeout=ARES_TIMEOUT) as client:
                resp = await client.get(url, headers={"Accept": "application/json"})
                if resp.status_code == 200:
                    return resp
                elif resp.status_code == 404:
                    logger.debug(f"ARES: IČO not found: {url}")
                    return resp
                elif resp.status_code == 429:
                    logger.warning(f"ARES: Rate limited (429), backing off")
                    await asyncio.sleep(ARES_BACKOFF_BASE * (2 ** attempt))
                    continue
                else:
                    logger.warning(f"ARES: HTTP {resp.status_code} for {url}")
        except httpx.TimeoutException:
            last_error = "timeout"
            logger.debug(f"ARES: Timeout for {url} (attempt {attempt + 1})")
        except httpx.TransportError as e:
            last_error = f"transport: {e}"
            logger.debug(f"ARES: Transport error for {url}: {e}")
        except Exception as e:
            last_error = f"unexpected: {e}"
            logger.debug(f"ARES: Unexpected error for {url}: {e}")
        
        if attempt < ARES_MAX_RETRIES - 1:
            await asyncio.sleep(ARES_BACKOFF_BASE * (2 ** attempt))
    
    logger.warning(f"ARES: Exhausted retries for {url} (last error: {last_error})")
    return None


def _parse_ares_response(data: dict, ico: str) -> ARESResult:
    """Parse ARES JSON response into structured result."""
    result = ARESResult(
        ico=ico,
        source_url=f"{ARES_BASE_URL}/{ico}",
        retrieved_at=datetime.now(UTC).isoformat(),
        raw_data=data,
    )
    
    try:
        # Main entity data
        if "obchodniJmeno" in data:
            result.legal_name = data["obchodniJmeno"]
        
        if "pravniForma" in data:
            result.legal_form = data["pravniForma"]
        
        # Registered address - use formatted textovaAdresa if available
        if "sidlo" in data and isinstance(data["sidlo"], dict):
            sidlo = data["sidlo"]
            if "textovaAdresa" in sidlo:
                result.registered_address = sidlo["textovaAdresa"]
            else:
                # Fallback: build from components
                addr_parts = []
                if "ulice" in sidlo:
                    addr_parts.append(sidlo["ulice"])
                if "cisloDomovni" in sidlo:
                    addr_parts.append(str(sidlo["cisloDomovni"]))
                if "cisloOrientacni" in sidlo and sidlo["cisloOrientacni"]:
                    addr_parts.append(f"/{sidlo['cisloOrientacni']}")
                if "mesto" in sidlo or "nazevObce" in sidlo:
                    addr_parts.append(sidlo.get("mesto") or sidlo.get("nazevObce", ""))
                if "psc" in sidlo:
                    addr_parts.append(str(sidlo["psc"]))
                if "stat" in sidlo or "nazevStatu" in sidlo:
                    addr_parts.append(sidlo.get("stat") or sidlo.get("nazevStatu", ""))
                if addr_parts:
                    result.registered_address = ", ".join(addr_parts)
        
        # Statutory representatives - not available in this ARES endpoint
        # Would require a different API endpoint (ekonomicke-subjekty/{ico}/statutarni-organy)
        result.statutory_representatives = []
        
        # Registration status from seznamRegistraci
        if "seznamRegistraci" in data and isinstance(data["seznamRegistraci"], dict):
            reg = data["seznamRegistraci"]
            # Check main registry statuses
            statuses = []
            for key in ["stavZdrojeRos", "stavZdrojeVr", "stavZdrojeRes", "stavZdrojeRzp"]:
                if key in reg:
                    statuses.append(f"{key}: {reg[key]}")
            if statuses:
                result.registration_status = "; ".join(statuses)
            
    except Exception as e:
        logger.warning(f"ARES: Parse error for IČO {ico}: {e}")
        result.error = f"parse_error: {e}"
    
    return result


async def fetch_ares(ico: str) -> ARESResult:
    """Fetch and parse ARES data for a given IČO.
    
    Args:
        ico: 8-digit Czech IČO (business registration number)
        
    Returns:
        ARESResult with parsed data or error information.
    """
    if not _validate_ico(ico):
        return ARESResult(
            ico=ico,
            error=f"invalid_ico_format: must be 8 digits",
        )
    
    url = f"{ARES_BASE_URL}/{quote(ico)}"
    resp = await _rate_limited_fetch(url)
    
    if resp is None:
        return ARESResult(
            ico=ico,
            source_url=url,
            retrieved_at=datetime.now(UTC).isoformat(),
            error="fetch_failed",
        )
    
    if resp.status_code == 404:
        return ARESResult(
            ico=ico,
            source_url=url,
            retrieved_at=datetime.now(UTC).isoformat(),
            error="not_found",
        )
    
    try:
        data = resp.json()
    except Exception as e:
        return ARESResult(
            ico=ico,
            source_url=url,
            retrieved_at=datetime.now(UTC).isoformat(),
            error=f"json_parse_error: {e}",
        )
    
    return _parse_ares_response(data, ico)


async def enrich_company_ares(state: StateManager, company_id: str, ico: str) -> dict:
    """Enrich a company with ARES data and store in database.
    
    Args:
        state: StateManager instance
        company_id: Internal company ID
        ico: Czech IČO to look up
        
    Returns:
        Dict with enrichment results.
    """
    result = await fetch_ares(ico)
    
    # Store enrichment record
    enrichment_id = f"ares-{ico}-{int(datetime.now(UTC).timestamp())}"
    
    enrichment_data = {
        "id": enrichment_id,
        "company_id": company_id,
        "source": "ares",
        "source_url": result.source_url,
        "source_ref": f"IČO: {ico}",
        "retrieved_at": result.retrieved_at,
        "raw_data_json": result.raw_data,
        "legal_name": result.legal_name,
        "legal_form": result.legal_form,
        "registered_address": result.registered_address,
        "statutory_representatives_json": result.statutory_representatives,
        "registration_status": result.registration_status,
        "error": result.error,
        "verified": result.error is None and result.legal_name is not None,
    }
    
    try:
        await state.add_ares_enrichment(enrichment_data)
        logger.info(f"ARES: Enriched company {company_id} (IČO: {ico}) - {'OK' if enrichment_data['verified'] else 'FAILED'}")
    except Exception as e:
        logger.error(f"ARES: Failed to store enrichment for {company_id}: {e}")
        enrichment_data["storage_error"] = str(e)
    
    return enrichment_data