"""Public business contacts and conservative local-search evidence."""

import json
import logging
import re
import unicodedata
from urllib.parse import unquote, urljoin, urlparse

import phonenumbers
from bs4 import BeautifulSoup

MAX_PAGE_BYTES = 1_500_000
CONTACT_PATHS = ("/kontakt", "/kontakty", "/contact", "/contact-us")
logger = logging.getLogger("rflow.collectors.business_contacts")


def folded(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text.lower())
                   if not unicodedata.combining(c))


def normalize_phone(raw: str, country: str = "") -> str:
    raw = unquote(raw.strip()).removeprefix("tel:").split(";")[0]
    if raw.startswith("00"):
        raw = "+" + raw[2:]
    if not raw.startswith("+") and not country:
        logger.debug("National phone has no country context")
        return ""
    try:
        number = phonenumbers.parse(raw, country or None)
    except phonenumbers.NumberParseException:
        logger.debug("Published phone could not be parsed")
        return ""
    if not phonenumbers.is_valid_number(number):
        logger.debug("Published phone is not a valid international number")
        return ""
    return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)


def schema_businesses(soup: BeautifulSoup) -> list[dict]:
    nodes: list[dict] = []

    def visit(value, depth=0):
        if depth > 20 or len(nodes) >= 100:
            return
        if isinstance(value, list):
            for child in value[:100]:
                visit(child, depth + 1)
        elif isinstance(value, dict):
            types = value.get("@type", [])
            types = types if isinstance(types, list) else [types]
            if any(t in {"LocalBusiness", "Organization", "Dentist", "MedicalClinic",
                         "Physiotherapy", "BeautySalon", "HairSalon", "Fictional Company 206ryCare",
                         "Restaurant", "Hotel", "AutoRepair", "RealEstateAgent",
                         "LodgingBusiness", "HealthAndBeautyBusiness"} for t in types
                   if isinstance(t, str)):
                nodes.append(value)
            for child in value.values():
                if isinstance(child, (dict, list)):
                    visit(child, depth + 1)

    for script in soup.find_all("script", type="application/ld+json"):
        try:
            visit(json.loads(script.get_text()))
        except (ValueError, RecursionError):
            logger.debug("Ignoring malformed business structured data")
            continue
    return nodes


def extract_contacts(html: str, url: str, country: str = "") -> list[dict]:
    from rflow.collectors.people import emails_on_page

    html = html[:MAX_PAGE_BYTES]
    soup = BeautifulSoup(html, "html.parser")
    nodes = schema_businesses(soup)
    findings: list[dict] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: str, value: str, raw: str):
        if value and (kind, value) not in seen:
            seen.add((kind, value))
            findings.append({"kind": kind, "value": value, "raw": raw[:500],
                             "evidence_url": url})

    def phone(raw, region=country):
        if isinstance(raw, str):
            add("phone", normalize_phone(raw, region), raw)

    for node in nodes:
        node_url = node.get("url")
        if isinstance(node_url, str) and urlparse(node_url).hostname and (
            urlparse(node_url).hostname.removeprefix("www.") !=
            (urlparse(url).hostname or "").removeprefix("www.")
        ):
            continue
        address = node.get("address")
        region = country
        if isinstance(address, dict):
            code = address.get("addressCountry")
            if isinstance(code, dict):
                code = code.get("name")
            if isinstance(code, str) and code.upper() in phonenumbers.SUPPORTED_REGIONS:
                region = code.upper()
            parts = [address.get(k) for k in
                     ("streetAddress", "postalCode", "addressLocality", "addressRegion", "addressCountry")]
            text = ", ".join(p for p in parts if isinstance(p, str) and p.strip())
            add("address", text, text)
        elif isinstance(address, str):
            add("address", address, address)
        for raw in node.get("telephone", []) if isinstance(node.get("telephone"), list) else [node.get("telephone")]:
            phone(raw, region)
        for hours in node.get("openingHours", []) if isinstance(node.get("openingHours"), list) else [node.get("openingHours")]:
            if isinstance(hours, str):
                add("opening_hours", hours, hours)
        specs = node.get("openingHoursSpecification", [])
        specs = specs if isinstance(specs, list) else [specs]
        for spec in specs:
            if isinstance(spec, dict) and spec.get("dayOfWeek") and spec.get("opens") and spec.get("closes"):
                raw = json.dumps({k: spec[k] for k in ("dayOfWeek", "opens", "closes")})
                add("opening_hours", raw, raw)
    for link in soup.find_all("a", href=True):
        href = str(link["href"]).strip()
        if href.lower().startswith("tel:"):
            phone(href[4:])
        target = urljoin(url, href).split("#")[0]
        parsed = urlparse(target)
        if parsed.scheme in ("http", "https") and parsed.hostname == urlparse(url).hostname:
            label = folded(link.get_text(" ", strip=True))
            if re.search(r"\b(kontakt\w*|contact)\b", label + " " + folded(parsed.path)):
                add("contact_page", target, href)
    for script in soup(["script", "style", "noscript"]):
        script.decompose()
    text = soup.get_text(" ", strip=True)
    for match in phonenumbers.PhoneNumberMatcher(text, country or None):
        if match.raw_string.startswith(("+", "00")):
            phone(match.raw_string)
    for match in re.finditer(r"(?<!\d)00\d[\d ().-]{8,20}(?!\d)", text):
        phone(match.group())
    # Bare Czech numbers need a phone label, not just nine digits (e.g. a tax ID).
    if country == "CZ":
        for match in re.finditer(r"(?i)\b(?:tel(?:efon)?\.?|mobil|volejte|phone)\s*:?\s*(\d{3}[ \u00a0.-]?\d{3}[ \u00a0.-]?\d{3})(?!\d)", text):
            phone(match.group(1))
    for element in soup.find_all("address"):
        raw = element.get_text(" ", strip=True)
        if re.search(r"\b\d{3}\s?\d{2}\b", raw):
            add("address", raw, raw)
    for table in soup.find_all("table"):
        raw = table.get_text(" ", strip=True)
        if len(raw) <= 500 and re.search(r"oteviraci doba|opening hours", folded(raw)):
            add("opening_hours", raw, raw)
    for email in emails_on_page(html):
        add("email", email, email)
    for form in soup.find_all("form"):
        fields = " ".join(str(field.get("name", "")) for field in form.find_all(["input", "textarea"]))
        if form.find("textarea") and re.search(r"(?i)email|e-mail|telefon|phone", fields):
            add("contact_form", url, str(form.get("action", "")))
    return findings


_SERVICE_GROUPS = (
    ("dentist dentists dental zubni zub", r"\b(?:zub\w*|stomatolog\w*|dental|dentist\w*)\b"),
    ("physiotherapy fyzioterapie rehabilitation", r"\b(?:fyzioterap\w*|rehabilit\w*|physiotherap\w*)\b"),
    ("Fictional Company 206ry Fictional Company 206rian Fictional Company 206rni", r"\b(?:Fictional Company 206r\w*|Fictional Company 206ry|Fictional Company 206rian\w*)\b"),
    ("hair kadernictvi barber barbershop", r"\b(?:kadern\w*|barber\w*|hair\s+salon)\b"),
    ("beauty kosmeticky kosmetika", r"\b(?:kosmeti\w*|beauty\s+salon)\b"),
    ("repair automotive autoservis", r"\b(?:autoservis\w*|autodiln\w*|auto\s+repair|car\s+repair)\b"),
    ("restaurant restaurants restaurace cafe kavarna", r"\b(?:restaurac\w*|restaurant\w*|kavarn\w*|caf[eé])\b"),
    ("hotel hotels accommodation ubytovani", r"\b(?:hotel\w*|penzion\w*|ubytov\w*|accommodation)\b"),
    ("estate realitni reality", r"\b(?:realit\w*|real\s+estate)\b"),
    ("medical clinic ordinace", r"\b(?:ordinac\w*|klinik\w*|medical\s+clinic)\b"),
)
_CITY_ALIASES = {"prague": "praha", "pilsen": "plzen"}
_CITY_FORMS = {
    "praha": ("praha", "praze", "prague"), "brno": ("brno", "brne"),
    "ostrava": ("ostrava", "ostrave"), "plzen": ("plzen", "plzni", "pilsen"),
}


def local_relevance(text: str, industry: str, location: str) -> str:
    """Relevant evidence, clear non-business evidence, or honest uncertainty."""
    content, term = folded(text), folded(industry)
    if re.search(r"\b(?:seznam|katalog)\s+(?:firem|ordinaci|salonu)|\b(?:directory of|list of)\b", content):
        return "rejected"
    patterns = [pattern for words, pattern in _SERVICE_GROUPS
                if set(term.split()) & set(words.split())]
    service = any(re.search(pattern, content) for pattern in patterns)
    if not patterns:
        service = bool(term and term in content)
    city = folded(location.split(",")[0].strip())
    city = _CITY_ALIASES.get(city, city)
    places = _CITY_FORMS.get(city, (city,))
    local = bool(city and any(re.search(rf"\b{re.escape(place)}\b", content) for place in places))
    if city in ("czech republic", "ceska republika", "cesko"):
        local = bool(re.search(r"\b(?:cesko|ceska republika|czech republic)\b", content))
    if not service and re.search(r"\b(?:global industrial|industrial manufacturing|aerospace manufacturing)\b", content):
        return "rejected"
    return "relevant" if service and local else "review"


def local_identity(html: str, industry: str, location: str) -> str:
    """Require the site's own service claim, not just its audience's industry."""
    soup = BeautifulSoup(html, "html.parser")
    for element in soup(["script", "style", "noscript"]):
        element.decompose()
    text = folded(soup.get_text(" ", strip=True))
    relevance = local_relevance(text, industry, location)
    if relevance != "relevant":
        return relevance
    term = folded(industry)
    patterns = [pattern for words, pattern in _SERVICE_GROUPS
                if set(term.split()) & set(words.split())]
    service = "|".join(patterns) if patterns else re.escape(term)
    supplier = r"\b(?:marketing|software|saas|supplier\w*|supplies|equipment|distributor\w*|dodavatel\w*|vybaveni)\b"
    headings = [folded(h.get_text(" ", strip=True)) for h in soup.find_all(["h1", "title"])]
    if any(re.search(supplier, heading) for heading in headings):
        return "review"
    audience = rf"(?:{supplier})[^.!?]{{0,100}}\b(?:for|to|pro)\b[^.!?]{{0,60}}(?:{service})"
    if re.search(audience, text):
        return "review"
    supplier_claim = (
        rf"\bour\s+(?:software|platform)\b|\b(?:we\s+(?:provide|offer|sell|develop|build)|"
        rf"poskytujeme|nabizime|dodavame|vyvijime)\b[^.!?]{{0,80}}(?:{supplier})")
    if re.search(supplier_claim, text):
        return "review"
    provider = (
        r"\b(?:ordinac\w*|stomatolog\w*|zubni\s+pec\w*|dental\s+(?:clinic|practice|care)|"
        r"dentist\w*|fyzioterap\w*|physiotherap\w*|Fictional Company 206r\w*|Fictional Company 206ry\s+(?:clinic|care)|"
        r"kadernictv\w*|hair\s+salon|barber\w*|kosmeti\w*\s+salon|beauty\s+salon|"
        r"autoservis\w*|autodiln\w*|(?:auto|car)\s+repair|restaurac\w*|restaurant\w*|"
        r"kavarn\w*|cafe|hotel\w*|penzion\w*|ubytovani|accommodation|"
        r"realitni\s+kancelar\w*|real\s+estate\s+agency|medical\s+clinic)\b"
    )
    own_heading = any(re.search(service, heading) and re.search(provider, heading)
                      for heading in headings)
    claims = re.finditer(
        r"\b(?:we\s+(?:provide|offer|run|operate)|our\s+(?:clinic|practice|salon)|"
        r"poskytujeme|nabizime|provozujeme|nase\s+(?:ordinace|klinika))\b"
        r"[^.!?]{0,80}", text)
    own_claim = any(re.search(service, claim.group()) and re.search(provider, claim.group())
                    and not re.search(supplier, claim.group()) for claim in claims)
    return "relevant" if own_heading or own_claim else "review"
