"""Local-business quality and bounded profiling, with fictional/mock data only."""

import asyncio
import json
import os

import httpx
import phonenumbers
import pytest
import pytest_asyncio

from rflow.collectors import discover as D
from rflow.collectors import profile as P
from rflow.collectors.business_contacts import (
    extract_contacts,
    local_identity,
    local_relevance,
    normalize_phone,
)
from rflow.collectors.people import emails_on_page, menu_links, title_matches
from rflow.config import EnvConfig, load_config
from rflow.models import Company
from rflow.models.prospect import Prospect
from rflow.pipeline import create_profile_contacts, run_profile_stage
from rflow.signals import seed_signal_catalog
from rflow.state import StateManager


@pytest_asyncio.fixture
async def state(tmp_path):
    state = StateManager(str(tmp_path / "test.db"))
    await state.init_db()
    await seed_signal_catalog(state)
    await state.set_signal_status("BUSINESS_CONTACT", "confirmed")
    yield state


@pytest.fixture
def config():
    config = load_config()
    config.icp = config.icp.model_copy(update={
        "industries": ["zubni ordinace"], "geography": ["Praha, Czech Republic"],
        "local_business": True, "country_code": "CZ", "language_code": "cs",
    })
    return config


def example_phone(country="CZ"):
    return phonenumbers.format_number(phonenumbers.example_number(country),
                                     phonenumbers.PhoneNumberFormat.E164)


@pytest.mark.parametrize("country", ["CZ", "GB", "US", "DE"])
def test_international_phone(country):
    number = example_phone(country)
    assert normalize_phone(number) == number
    assert normalize_phone("00" + number[1:]) == number


def test_czech_phone_sources_and_tax_id():
    number = example_phone()
    national = number[4:]
    html = (f'<a href="tel:{number}">Call</a><p>Telefon: {national}</p>'
            f'<script type="application/ld+json">{{"@type":"LocalBusiness","telephone":"{number}"}}</script>'
            '<p>ICO: 123456789</p>')
    phones = [f for f in extract_contacts(html, "https://salon.test", "CZ") if f["kind"] == "phone"]
    assert len(phones) == 1 and phones[0]["value"] == number
    assert phones[0]["evidence_url"] == "https://salon.test"
    assert normalize_phone(national) == ""
    assert normalize_phone("123", "CZ") == ""


def test_visible_international_phone():
    number = example_phone("GB")
    got = extract_contacts(f"<p>Call {number}</p>", "https://salon.test")
    assert any(f["value"] == number for f in got)


def test_email_address_hours_and_real_contact_form():
    html = ('<a href="/kontakt">Kontakt</a><p>info [at] salon [dot] cz</p>'
            '<script type="application/ld+json">'
            '{"@type":"LocalBusiness","email":"office@salon.test","address":'
            '{"streetAddress":"Example street 1","postalCode":"10000","addressLocality":"Praha","addressCountry":"CZ"},'
            '"openingHours":"Mo-Fr 09:00-17:00"}</script>'
            '<form><input name="email"><textarea name="message"></textarea></form>'
            '<form><input name="search"></form>')
    got = extract_contacts(html, "https://salon.test", "CZ")
    kinds = [f["kind"] for f in got]
    assert kinds.count("email") == 2
    assert kinds.count("contact_form") == 1
    assert {"address", "opening_hours", "contact_page"} <= set(kinds)
    assert len(emails_on_page(html)) == 2


def test_schema_other_business_contact_is_not_used():
    number = example_phone()
    html = f'<script type="application/ld+json">{{"@type":"Organization","url":"https://agency.test","telephone":"{number}"}}</script>'
    assert not extract_contacts(html, "https://salon.test", "CZ")


def test_czech_menu_and_owner_title():
    links = menu_links('<a href="/kontakt">Kontakt</a><a href="/o-nas">O nas</a>', "https://salon.test")
    assert len(links) == 2
    assert title_matches("Majitelka", ["Owner"])
    assert not Prospect(phone=example_phone()).is_valid()
    assert Prospect(first_name="Nora", last_name="Example", title="Owner", email_status="guess").is_valid()


def test_czech_menu_preserves_site_and_page_filters():
    html = (
        '<a href="/nas-tym">Náš tým</a><a href="/o-n%C3%A1s">O nás</a>'
        '<a href="/kontakty">Kontakty</a><a href="https://other.test/kontakt">Kontakt</a>'
        '<a href="/blog/kontakt/">Kontakt</a>'
    )
    assert menu_links(html, "https://salon.test/") == [
        "https://salon.test/nas-tym", "https://salon.test/o-n%C3%A1s",
        "https://salon.test/kontakty",
    ]


@pytest.mark.parametrize("title", ["Majitel", "Majitelka", "Spolumajitel", "Spolumajitelka"])
def test_czech_owner_titles_match_both_directions(title):
    assert title_matches(title, ["Owner"])
    assert title_matches("Owner", [title])
    assert not title_matches(f"Bývalá {title}", ["Owner"])
    assert not title_matches(f"Asistentka {title}", ["Owner"])


@pytest.mark.parametrize(("text", "industry", "place", "expected"), [
    ("Zubni ordinace Praha. Kontakt.", "dentists", "Prague, Czech Republic", "relevant"),
    ("Zubni ordinace v Praze", "dentists", "Praha", "relevant"),
    ("Fyzioterapie Brno", "physiotherapy clinics", "Brno", "relevant"),
    ("Autoservis Plzen", "car repair shops", "Plzen", "relevant"),
    ("Example salon", "beauty salons", "Praha", "review"),
    ("Industrial manufacturing worldwide", "dentists", "Praha", "rejected"),
    ("Katalog firem: zubni ordinace Praha", "dentists", "Praha", "rejected"),
])
def test_relevance(text, industry, place, expected):
    assert local_relevance(text, industry, place) == expected
    assert not D.is_junk("small-salon.test", "Small Salon")


@pytest.mark.asyncio
async def test_serper_local_options_limits_and_snippet(config):
    seen = []
    def mock(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"organic": [
            {"title": "Example Clinic", "link": "https://clinic.test", "snippet": "Zubni ordinace Praha", "position": 1},
            {"title": "Second Clinic", "link": "https://second.test", "position": 2},
        ]})
    query = D.build_queries(config, depth=10, limit=1)[0]
    async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as client:
        got = await D.Serper().fetch(client, {"serper_api_key": "fictional"}, query)
    assert len(got) == 1 and got[0].snippet == "Zubni ordinace Praha"
    assert seen[0]["gl"] == "cz" and seen[0]["hl"] == "cs" and seen[0]["num"] == 1


@pytest.mark.asyncio
async def test_serper_malformed_rows():
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"organic": [None, {"link": "javascript:alert(1)"},
                                                       {"title": "Example", "link": "https://clinic.test"}]})
    )) as client:
        assert len(await D.Serper().fetch(client, {"serper_api_key": "fictional"}, D.DiscoveryQuery("dentist"))) == 1


@pytest.mark.asyncio
async def test_discovery_review_dedup_and_provenance(state, config, monkeypatch):
    class Provider(D.DiscoveryProvider):
        key = "fake"
        def estimate(self, queries):
            return 0
        async def fetch(self, *args):
            return [D.Business(name="Example", raw_title="Zubni ordinace Praha", domain="clinic.test",
                               website="https://clinic.test", source_url="https://clinic.test", provider="fake"),
                    D.Business(name="Unknown", domain="unknown.test", provider="fake"),
                    D.Business(name="Industrial", raw_title="Global industrial manufacturing",
                               domain="industrial.test", provider="fake")]
    monkeypatch.setitem(D.PROVIDERS, "fake", Provider())
    monkeypatch.setattr("rflow.config.load_env", lambda: EnvConfig())
    queries = [D.DiscoveryQuery("dentists", "Praha"), D.DiscoveryQuery("zubni ordinace", "Praha")]
    first = await D.run_discovery(state, config, "fake", queries)
    second = await D.run_discovery(state, config, "fake", queries)
    assert first.new_companies == 2 and second.new_companies == 0
    assert first.review == 1 and first.junk == 2
    async with state._connect() as db:
        assert (await (await db.execute("SELECT COUNT(*) FROM discovery_sources")).fetchone())[0] == 8
        assert (await (await db.execute("SELECT COUNT(*) FROM companies")).fetchone())[0] == 2


@pytest.mark.asyncio
async def test_serper_location_not_promoted_to_fact(state):
    company_id, _ = await D._upsert(
        state, D.Business(name="Example", domain="clinic.test", provider="serper",
                          location="Praha", snippet="Search snippet"),
        D.DiscoveryQuery("dentist", "Praha"), local_business=True)
    company = await state.get_company(company_id)
    assert company.location == "" and company.description == "Search snippet"


def install_client(monkeypatch, handler):
    monkeypatch.setattr(P, "public_http_client", lambda **kwargs:
                        httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs))


@pytest.mark.parametrize("html", [
    "<h1>Example Marketing</h1><p>We sell marketing services to dental clinics in Praha.</p>",
    "<h1>Dental clinic software Praha</h1><p>We offer dental software for clinics.</p>",
    "<h1>Example Supplier</h1><p>Equipment for dentists in Praha.</p>",
    "<h1>Dentists suppliers Praha</h1>",
    "<h1>Example</h1><p>Dental clinics in Praha trust our software.</p>",
    "<h1>Dentists in Praha</h1><p>We develop software for appointment management.</p>",
    "<h1>Dentists in Praha</h1><p>Our software handles appointment management.</p>",
    "<h1>Example</h1><p>We offer dental software in Praha.</p>",
    "<h1>Example</h1><p>We supply dental equipment in Praha.</p>",
])
def test_suppliers_do_not_establish_business_identity(html):
    assert local_identity(html, "dentists", "Praha") == "review"


@pytest.mark.parametrize("html", [
    "<h1>Zubni ordinace Praha</h1>",
    "<h1>Example Clinic</h1><p>We provide dental care in Praha.</p>",
    "<h1>Example</h1><p>Poskytujeme stomatologickou peci v Praze.</p>",
    "<h1>Example</h1><p>We operate a dental clinic in Praha.</p>",
    "<h1>Dental Clinic Praha</h1>",
])
def test_own_service_claim_establishes_business_identity(html):
    assert local_identity(html, "dentists", "Praha") == "relevant"


@pytest.mark.parametrize(("heading", "industry"), [
    ("Fyzioterapie", "physiotherapy clinics"),
    ("Fictional Company 206rni ordinace", "Fictional Company 206ry clinics"),
    ("Kadernictvi", "hair salons"),
    ("Kosmeticky salon", "beauty salons"),
    ("Autoservis", "car repair shops"),
    ("Restaurace", "restaurants"),
    ("Hotel", "hotels"),
    ("Realitni kancelar", "real estate agencies"),
])
def test_basic_local_service_heading_remains_valid(heading, industry):
    assert local_identity(f"<h1>{heading} Praha</h1>", industry, "Praha") == "relevant"


@pytest.mark.asyncio
async def test_structured_contact_address_still_contributes_location(state, config, monkeypatch):
    home = ('<h1>Zubni ordinace</h1><a href="mailto:info@clinic.test">Email</a>'
            '<script type="application/ld+json">'
            '{"@type":"Dentist","address":{"addressLocality":"Praha","addressCountry":"CZ"}}'
            '</script>')
    install_client(monkeypatch, lambda r: httpx.Response(
        200, text=home, headers={"content-type": "text/html"}))
    company_id = await state.add_company(Company(name="Example", domain="clinic.test"))
    _, run_id = await P.profile_companies(state, [{
        "id": company_id, "domain": "clinic.test", "industry": "dentists", "location": "Praha",
    }], config)
    attempt = (await state.get_profile_attempts(run_id=run_id))[0]
    assert attempt["identity_status"] == "validated" and attempt["status"] == "completed"


@pytest.mark.asyncio
async def test_supplier_with_public_contact_is_not_validated(state, config, monkeypatch):
    html = ('<h1>Example Marketing</h1><p>We sell marketing services to dental clinics in Praha.</p>'
            '<a href="mailto:info@supplier.test">Email</a>')
    install_client(monkeypatch, lambda r: httpx.Response(
        200 if r.url.path == "/" else 404, text=html, headers={"content-type": "text/html"}))
    company_id = await state.add_company(Company(name="Example", domain="supplier.test"))
    _, run_id = await P.profile_companies(state, [{
        "id": company_id, "domain": "supplier.test", "industry": "dentists", "location": "Praha",
    }], config)
    attempt = (await state.get_profile_attempts(run_id=run_id))[0]
    assert attempt["identity_status"] == "review" and attempt["status"] == "review"
    assert not await state.companies_with_validated_profile()
    assert await state.count_writable_prospects() == 0


@pytest.mark.asyncio
async def test_contact_page_service_and_location_validate_identity(state, config, monkeypatch):
    home = '<h1>Example Clinic</h1><a href="/kontakt">Kontakt</a>'
    contact = ('<h1>Example</h1><p>We provide dental care in Praha.</p>'
               '<a href="mailto:info@clinic.test">Email</a>')
    def respond(request):
        return httpx.Response(200, text=contact if request.url.path == "/kontakt" else home,
                              headers={"content-type": "text/html"})
    install_client(monkeypatch, respond)
    company_id = await state.add_company(Company(name="Example", domain="clinic.test"))
    _, run_id = await P.profile_companies(state, [{
        "id": company_id, "domain": "clinic.test", "industry": "dentists", "location": "Praha",
    }], config)
    attempt = (await state.get_profile_attempts(run_id=run_id))[0]
    assert attempt["status"] == "completed" and attempt["identity_status"] == "validated"
    observations = await state.get_observations(company_id=company_id, signal_code="BUSINESS_CONTACT")
    assert any(o["evidence_url"] == "https://clinic.test/kontakt" for o in observations)


@pytest.mark.asyncio
async def test_optional_signals_cannot_block_local_contact_validation(state, config, monkeypatch):
    from rflow.signals import SIGNAL_CATALOG
    for signal in SIGNAL_CATALOG:
        if signal["collector"] == "profile":
            await state.set_signal_status(signal["code"], "confirmed")
    seen = []
    def respond(request):
        seen.append(request.url.path)
        pages = {
            "/": '<h1>Example</h1><a href="/kontakt">Kontakt</a>',
            "/kontakt": ('<h1>Zubni ordinace Praha</h1>'
                         '<a href="mailto:info@clinic.test">Email</a>'),
        }
        text = pages.get(request.url.path, "")
        return httpx.Response(200 if text else 404, text=text, headers={"content-type": "text/html"})
    install_client(monkeypatch, respond)
    company_id = await state.add_company(Company(name="Example", domain="clinic.test"))
    _, run_id = await P.profile_companies(state, [{
        "id": company_id, "domain": "clinic.test", "industry": "dentists", "location": "Praha",
    }], config)
    attempt = (await state.get_profile_attempts(run_id=run_id))[0]
    assert seen[:2] == ["/", "/kontakt"] and len(seen) == 16
    assert attempt["status"] == "completed" and attempt["identity_status"] == "validated"
    assert attempt["error"] == "optional_request_budget_exhausted"
    assert len(await state.companies_with_validated_profile()) == 1
    assert (await state.get_run(run_id))["status"] == "completed"
    assert not await state.get_observations(signal_code="HIRING_ROLE")


@pytest.mark.asyncio
async def test_budget_interruption_does_not_invent_negative_funding(state, config, monkeypatch):
    install_client(monkeypatch, lambda r: httpx.Response(
        200, text='<h1>Zubni ordinace Praha</h1><a href="mailto:info@clinic.test">Email</a>',
        headers={"content-type": "text/html"}))
    company_id = await state.add_company(Company(name="Example", domain="clinic.test"))
    run_id = await state.start_run("profile")
    async with P.ProfileCollector(
        state, confirmed={"BUSINESS_CONTACT", "FUNDING_ROUND"}, config=config,
    ) as collector:
        collector.request_limit = 1
        await collector.run([{
            "id": company_id, "domain": "clinic.test", "industry": "dentists", "location": "Praha",
        }], run_id)
    attempt = (await state.get_profile_attempts(run_id=run_id))[0]
    assert attempt["status"] == "completed" and attempt["identity_status"] == "validated"
    assert attempt["error"] == "optional_request_budget_exhausted"
    assert not await state.get_observations(signal_code="FUNDING_ROUND")


@pytest.mark.asyncio
async def test_core_budget_exhaustion_stays_review_not_failed_identity(state, config, monkeypatch):
    monkeypatch.setattr(P.ProfileCollector, "_additional_signals", no_optional_signals)
    home = '<h1>Example</h1><a href="/kontakt">Kontakt</a>'
    install_client(monkeypatch, lambda r: httpx.Response(
        200, text=home, headers={"content-type": "text/html"}))
    company_id = await state.add_company(Company(name="Example", domain="clinic.test"))
    run_id = await state.start_run("profile")
    async with P.ProfileCollector(state, confirmed={"BUSINESS_CONTACT"}, config=config) as collector:
        collector.request_limit = 1
        await collector.run([{"id": company_id, "domain": "clinic.test",
                              "industry": "dentists", "location": "Praha"}], run_id)
    attempt = (await state.get_profile_attempts(run_id=run_id))[0]
    assert attempt["status"] == "review" and attempt["identity_status"] == "review"
    assert attempt["error"] == "request_budget_exhausted"


async def no_optional_signals(*args):
    pass


@pytest.mark.asyncio
async def test_slow_optional_signals_preserve_validated_core(state, config, monkeypatch):
    async def slow(*args):
        await asyncio.sleep(10)
    monkeypatch.setattr(P.ProfileCollector, "_additional_signals", slow)
    install_client(monkeypatch, lambda r: httpx.Response(
        200, text='<h1>Zubni ordinace Praha</h1><a href="mailto:info@clinic.test">Email</a>',
        headers={"content-type": "text/html"}))
    company_id = await state.add_company(Company(name="Example", domain="clinic.test"))
    run_id = await state.start_run("profile")
    async with P.ProfileCollector(state, confirmed={"BUSINESS_CONTACT"}, config=config) as collector:
        collector.company_timeout = 1.1
        await asyncio.wait_for(collector.run([{
            "id": company_id, "domain": "clinic.test", "industry": "dentists", "location": "Praha",
        }], run_id), 1)
    attempt = (await state.get_profile_attempts(run_id=run_id))[0]
    assert attempt["status"] == "completed" and attempt["identity_status"] == "validated"
    assert attempt["error"] == "optional_deadline_exceeded" and attempt["contact_count"] == 1


@pytest.mark.asyncio
async def test_timeout_retry_limit_and_cache(state, monkeypatch):
    seen = []
    def mock(request):
        seen.append(request)
        raise httpx.ConnectTimeout("fictional timeout", request=request)
    install_client(monkeypatch, mock)
    async with P.ProfileCollector(state, timeout=0.01) as collector:
        assert collector._client.timeout.read == 0.01
        assert await collector._get("https://clinic.test") == ""
        assert await collector._get("https://clinic.test") == ""
    assert len(seen) == 2


@pytest.mark.asyncio
async def test_permanent_failure_not_retried(state, monkeypatch):
    seen = []
    def mock(request):
        seen.append(request)
        return httpx.Response(404)
    install_client(monkeypatch, mock)
    async with P.ProfileCollector(state) as collector:
        assert await collector._get("https://clinic.test") == ""
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_transient_failure_bounded_then_success(state, monkeypatch):
    seen = []
    def mock(request):
        seen.append(request)
        return httpx.Response(503 if len(seen) == 1 else 200, text="<p>Example</p>",
                              headers={"content-type": "text/html"})
    install_client(monkeypatch, mock)
    async with P.ProfileCollector(state) as collector:
        assert await collector._get("https://clinic.test")
    assert len(seen) == 2


@pytest.mark.asyncio
async def test_oversize_and_request_budget(state, monkeypatch):
    install_client(monkeypatch, lambda r: httpx.Response(
        200, content=b"x" * (P.MAX_PAGE_BYTES + 1), headers={"content-type": "text/html"}))
    async with P.ProfileCollector(state) as collector:
        collector.request_limit = 1
        assert await collector._get("https://clinic.test") == ""
        assert await collector._get("https://clinic.test/contact") == ""
        assert collector.request_counts["clinic.test"] == 1
        assert collector.fetch_errors["https://clinic.test/contact"] == "request_budget_exhausted"


@pytest.mark.asyncio
async def test_failed_website_finishes_run_honestly(state, config, monkeypatch):
    install_client(monkeypatch, lambda r: httpx.Response(404))
    company_id = await state.add_company(Company(name="Example", domain="clinic.test"))
    _, run_id = await P.profile_companies(state, [{"id": company_id, "domain": "clinic.test"}], config)
    run = await state.get_run(run_id)
    assert run["status"] == "failed" and run["failed"] == run["attempted"] == 1
    assert run["records"] == 0 and run["ended_at"]
    attempt = (await state.get_profile_attempts(run_id=run_id))[0]
    assert attempt["reachable"] == 0 and attempt["status"] == "failed"


@pytest.mark.asyncio
async def test_profile_contact_storage_and_qualification(state, config, monkeypatch):
    number = example_phone()
    home = f'<h1>Zubni ordinace Praha</h1><a href="tel:{number}">Telefon</a><a href="mailto:info@clinic.test">Email</a>'
    install_client(monkeypatch, lambda r: httpx.Response(200, text=home, headers={"content-type": "text/html"}))
    company_id = await state.add_company(Company(name="Example Clinic", domain="clinic.test", industry="dentists", location="Praha"))
    count, run_id = await P.profile_companies(state, [{"id": company_id, "domain": "clinic.test",
                                                     "industry": "dentists", "location": "Praha"}], config)
    assert count >= 2
    assert (await state.get_company(company_id)).phone == number
    attempt = (await state.get_profile_attempts(run_id=run_id))[0]
    assert attempt["identity_status"] == "validated" and attempt["status"] == "completed"
    assert await create_profile_contacts(state, config) == 1
    assert await create_profile_contacts(state, config) == 0
    prospect = (await state.get_contacts_for_company(company_id))[0]
    assert prospect.email == "info@clinic.test" and prospect.email_status == "guess"
    assert not prospect.email_verified and await state.count_writable_prospects() == 0


@pytest.mark.asyncio
async def test_unconfirmed_contacts_not_stored(state, config, monkeypatch):
    await state.set_signal_status("BUSINESS_CONTACT", "proposed")
    await state.set_signal_status("TECH_STACK", "confirmed")
    install_client(monkeypatch, lambda r: httpx.Response(200, text='<h1>Zubni ordinace Praha</h1><a href="mailto:info@clinic.test">Email</a>',
                                                         headers={"content-type": "text/html"}))
    company_id = await state.add_company(Company(name="Example", domain="clinic.test"))
    await P.profile_companies(state, [{"id": company_id, "domain": "clinic.test"}], config)
    assert not await state.get_observations(signal_code="BUSINESS_CONTACT")
    with pytest.raises(ValueError, match="Confirm"):
        await create_profile_contacts(state, config)


@pytest.mark.asyncio
async def test_company_deadline_and_safe_concurrency(state, monkeypatch):
    current = maximum = 0
    async def blocked(self, *args):
        nonlocal current, maximum
        current += 1
        maximum = max(maximum, current)
        try:
            await asyncio.sleep(10)
        finally:
            current -= 1
    monkeypatch.setattr(P.ProfileCollector, "profile_company", blocked)
    companies = [{"id": await state.add_company(Company(name="Example", domain=f"clinic{i}.test")),
                  "domain": f"clinic{i}.test"} for i in range(5)]
    run_id = await state.start_run("profile")
    async with P.ProfileCollector(state) as collector:
        collector.company_timeout = 0.02
        await asyncio.wait_for(collector.run(companies, run_id), 1)
    assert maximum == 3 and current == 0
    run = await state.get_run(run_id)
    assert run["attempted"] == run["failed"] == 5


@pytest.mark.asyncio
async def test_cancellation_finalizes_run(state, monkeypatch):
    entered = asyncio.Event()
    async def blocked(self, *args):
        entered.set()
        await asyncio.sleep(10)
    monkeypatch.setattr(P.ProfileCollector, "profile_company", blocked)
    company_id = await state.add_company(Company(name="Example", domain="clinic.test"))
    task = asyncio.create_task(P.profile_companies(state, [{"id": company_id, "domain": "clinic.test"}]))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    run = (await state.get_runs())[0]
    assert run["status"] == "cancelled" and run["ended_at"]
    assert (await state.get_profile_attempts())[0]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_stale_recovery_preserves_live_owner_and_history(state, monkeypatch):
    active = await state.start_run("profile")
    dead = await state.start_run("profile")
    async with state._connect() as db:
        await db.execute("UPDATE runs SET heartbeat_at = '2000-01-01' WHERE id IN (?, ?)", (active, dead))
        await db.execute("UPDATE runs SET owner_pid = 999999 WHERE id = ?", (dead,))
        await db.commit()
    real_kill = os.kill
    def kill(pid, signal):
        if pid == 999999:
            raise ProcessLookupError
        return real_kill(pid, signal)
    monkeypatch.setattr(os, "kill", kill)
    assert await state.sweep_stale_runs() == 1
    assert (await state.get_run(active))["status"] == "running"
    assert (await state.get_run(dead))["status"] == "stale"
    assert len(await state.get_runs()) == 2


@pytest.mark.asyncio
async def test_profile_run_selector_and_no_signals_no_success(state):
    one = await state.add_company(Company(name="One", domain="one.test"))
    await state.add_company(Company(name="Two", domain="two.test"))
    run = await state.start_run("discover")
    await state.record_discovery_source(one, run, "dentist Praha", "https://one.test",
                                        "fake", "Example", "", "review", "Praha")
    pending = await state.companies_needing_profile(discovery_run_id=run)
    assert [c["id"] for c in pending] == [one]
    await state.set_signal_status("BUSINESS_CONTACT", "proposed")
    assert await run_profile_stage(state, discovery_run_id=run) == (0, 0, "")


@pytest.mark.asyncio
async def test_twenty_relevant_contactable_businesses_not_uncertain_or_industrial(state, config, monkeypatch):
    class Provider(D.DiscoveryProvider):
        key = "fake"
        def estimate(self, queries):
            return 0
        async def fetch(self, *args):
            return [D.Business(name=f"Example Clinic {i}", raw_title="Zubni ordinace Praha",
                               domain=f"clinic{i}.test", source_url=f"https://clinic{i}.test", provider="fake")
                    for i in range(20)] + [
                D.Business(name="Industrial", raw_title="Global industrial manufacturing",
                           domain="industrial.test", provider="fake"),
                D.Business(name="Uncertain", domain="uncertain.test", provider="fake"),
            ]
    monkeypatch.setitem(D.PROVIDERS, "fake", Provider())
    monkeypatch.setattr("rflow.config.load_env", lambda: EnvConfig())
    report = await D.run_discovery(state, config, "fake", [D.DiscoveryQuery("dentists", "Praha")])
    number = example_phone()
    def mock(request):
        text = (f'<h1>Zubni ordinace Praha</h1><a href="tel:{number}">Telefon</a>'
                f'<a href="mailto:info@{request.url.host}">Email</a>') if request.url.host != "uncertain.test" else "<h1>Example</h1>"
        return httpx.Response(200, text=text, headers={"content-type": "text/html"})
    install_client(monkeypatch, mock)
    await run_profile_stage(state, limit=30, config=config, discovery_run_id=report.run_id)
    qualified = await state.companies_with_validated_profile(report.run_id, limit=30)
    assert len(qualified) == 20
    assert all(c["phone"] == number for c in qualified)
    assert report.review == 1 and report.junk == 1
    assert await create_profile_contacts(state, config, limit=20, discovery_run_id=report.run_id) == 20


@pytest.mark.asyncio
async def test_progress_commits_before_job_finishes(state, config, monkeypatch):
    release, committed = asyncio.Event(), asyncio.Event()
    original = state.complete_profile_attempt
    async def complete(*args, **kwargs):
        await original(*args, **kwargs)
        committed.set()
    monkeypatch.setattr(state, "complete_profile_attempt", complete)
    async def mock(request):
        if request.url.host == "second.test":
            await release.wait()
        text = f'<h1>Zubni ordinace Praha</h1><a href="mailto:info@{request.url.host}">Email</a>'
        return httpx.Response(200, text=text, headers={"content-type": "text/html"})
    install_client(monkeypatch, mock)
    companies = [{"id": await state.add_company(Company(name="Example", domain=domain)),
                  "domain": domain, "industry": "dentists", "location": "Praha"}
                 for domain in ["first.test", "second.test"]]
    task = asyncio.create_task(P.profile_companies(state, companies, config))
    try:
        await asyncio.wait_for(committed.wait(), 2)
        run = (await state.get_runs())[0]
        assert run["status"] == "running" and run["attempted"] == 1 and run["records"] > 0
        assert run["heartbeat_at"] and not task.done()
    finally:
        release.set()
        await task


@pytest.mark.asyncio
async def test_slow_stream_has_total_deadline(state, monkeypatch):
    class Slow(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"<html>"
            await asyncio.sleep(10)
    monkeypatch.setattr(P, "TIMEOUT", httpx.Timeout(connect=0.01, read=0.01, write=0.01, pool=0.01))
    install_client(monkeypatch, lambda r: httpx.Response(200, stream=Slow(), headers={"content-type": "text/html"}))
    async with P.ProfileCollector(state, timeout=0.01) as collector:
        assert await asyncio.wait_for(collector._get("https://slow.test"), 1) == ""
        assert collector.request_counts["slow.test"] == 2
        assert collector.fetch_errors["https://slow.test"] == "TimeoutError"


@pytest.mark.asyncio
async def test_additive_migration_preserves_existing_rows(tmp_path):
    import sqlite3

    from rflow.state import MIGRATIONS
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as db:
        for script in MIGRATIONS[:16]:
            db.executescript(script)
        db.execute("PRAGMA user_version = 16")
        db.execute("INSERT INTO companies (id, name, domain) VALUES ('old', 'Example', 'old.test')")
        db.execute("INSERT INTO runs (id, stage, status) VALUES ('history', 'profile', 'running')")
    state = StateManager(str(path))
    await state.init_db()
    assert (await state.get_company("old")).domain == "old.test"
    assert (await state.get_run("history"))["status"] == "running"
    assert not await state.get_profile_attempts()


def test_estimate_does_not_initialize_database(config, monkeypatch, capsys):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from rflow.cli import cmd_discover
    initialize = AsyncMock(side_effect=AssertionError("Estimate tried to migrate"))
    monkeypatch.setattr(StateManager, "init_db", initialize)
    monkeypatch.setattr("rflow.config.load_config", lambda: config)
    monkeypatch.setattr("rflow.config.load_env", lambda: EnvConfig())
    cmd_discover(SimpleNamespace(provider="serper", providers=False, estimate=True,
                                 city="", depth=10, limit=10, preset="", max_spend=0.002))
    initialize.assert_not_called()
    assert "Estimate only" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_scoped_force_uses_selected_run_context_not_latest_or_old_industry(state, config, monkeypatch):
    one = await state.add_company(Company(name="Example", domain="one.test", industry="industrial"))
    two = await state.add_company(Company(name="Other", domain="two.test"))
    target = await state.start_run("discover")
    other = await state.start_run("discover")
    await state.record_discovery_source(one, target, "fyzioterapie", "https://one.test",
                                        "fake", "Example", "", "review", "Praha")
    await state.record_discovery_source(one, other, "dentists", "https://one.test",
                                        "fake", "Example", "", "review", "Brno")
    await state.record_discovery_source(two, other, "dentists", "https://two.test",
                                        "fake", "Other", "", "review", "Brno")
    async with state._connect() as db:
        await db.execute("UPDATE companies SET profile_checked_at=CURRENT_TIMESTAMP")
        await db.commit()
    assert not await state.companies_needing_profile(discovery_run_id=target)
    pending = await state.companies_needing_profile(discovery_run_id=target, force=True)
    assert [c["id"] for c in pending] == [one]
    assert pending[0]["industry"] == pending[0]["discovery_query"] == "fyzioterapie"
    assert pending[0]["query_location"] == "Praha"
    assert (await state.get_company(one)).industry == "industrial"
    install_client(monkeypatch, lambda r: httpx.Response(
        200, text='<h1>Fyzioterapie v Praze</h1><a href="mailto:info@one.test">Email</a>',
        headers={"content-type": "text/html"}))
    attempted, observations, profile_run = await run_profile_stage(
        state, config=config, discovery_run_id=target, force=True)
    assert attempted == 1 and observations > 0
    params = json.loads((await state.get_run(profile_run))["params_json"])
    assert params["discovery_run_id"] == target and params["companies"] == 1
    from rflow.qualification import qualify_discovery
    rows = qualify_discovery(state.db_path, target)
    assert len(rows) == 1 and rows[0]["category"] == 1
    email = next(c for c in rows[0]["contacts"] if c["kind"] == "email")
    assert email["email_syntax_valid"] and email["email_domain_valid"] is None
    assert email["email_unverified"] and not email["email_deliverability_verified"]
    assert rows[0]["marketing_permission"] == "not_assessed"
    assert rows[0]["location"] == "" and rows[0]["target_location"] == "Praha"
    async with state._connect() as db:
        for table in ("prospects", "outbox", "campaigns", "conversations", "outreach_authorizations",
                      "outreach_email_checks", "outreach_send_attempts"):
            async with db.execute(f"SELECT COUNT(*) FROM {table}") as cursor:
                assert (await cursor.fetchone())[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("run_id,force", [("", True), ("missing", False), ("missing", True)])
async def test_profile_refuses_unknown_scope_or_unscoped_force(state, run_id, force):
    with pytest.raises(ValueError):
        await state.companies_needing_profile(discovery_run_id=run_id, force=force)


@pytest.mark.asyncio
async def test_profile_rejects_non_discovery_scope(state):
    run = await state.start_run("profile")
    with pytest.raises(ValueError, match="discovery run"):
        await state.companies_needing_profile(discovery_run_id=run)


@pytest.mark.asyncio
async def test_qualification_is_read_only_and_does_not_use_unrelated_profile(state):
    import sqlite3

    from rflow.qualification import qualify_discovery
    one = await state.add_company(Company(name="Example", domain="one.test"))
    target = await state.start_run("discover")
    other = await state.start_run("discover")
    await state.record_discovery_source(one, target, "dentists", "https://one.test",
                                        "fake", "Example", "", "review", "Praha")
    profile_run = await state.start_run("profile", params={"discovery_run_id": other})
    attempt = await state.start_profile_attempt(one, profile_run)
    await state.complete_profile_attempt(
        attempt, status="completed", reachable=True, identity_status="validated",
        contact_count=1, source_url="https://one.test", error="")
    def snapshot():
        with sqlite3.connect(state.db_path) as db:
            return list(db.iterdump())
    before = snapshot()
    rows = qualify_discovery(state.db_path, target)
    assert rows[0]["category"] == 3 and rows[0]["contacts"] == []
    assert snapshot() == before
    with pytest.raises(ValueError):
        qualify_discovery(state.db_path, "unknown")


@pytest.mark.asyncio
async def test_no_profile_never_calls_profile_stage(state, config, monkeypatch):
    from unittest.mock import AsyncMock

    from rflow.pipeline import run_prospecting
    discovery = D.DiscoveryReport(provider="fake")
    monkeypatch.setattr(D, "run_discovery", AsyncMock(return_value=discovery))
    profile = AsyncMock(side_effect=AssertionError("Automatic profiling"))
    monkeypatch.setattr("rflow.pipeline.run_profile_stage", profile)
    result = await run_prospecting(state, config, profile=False)
    profile.assert_not_called()
    assert result.skipped == "profiling skipped"


def test_profile_cli_reports_scoped_selection(config, monkeypatch, capsys):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from rflow.cli import cmd_profile
    monkeypatch.setattr(StateManager, "init_db", AsyncMock())
    selected = AsyncMock(return_value=[{"id": "one"}])
    monkeypatch.setattr(StateManager, "companies_needing_profile", selected)
    stage = AsyncMock(return_value=(1, 2, ""))
    monkeypatch.setattr("rflow.pipeline.run_profile_stage", stage)
    monkeypatch.setattr("rflow.config.load_config", lambda: config)
    cmd_profile(SimpleNamespace(limit=20, stale_days=90, run_id="target", force=True))
    assert "Selected 1 companies" in capsys.readouterr().out
    selected.assert_awaited_once_with(limit=20, stale_days=90, discovery_run_id="target", force=True)
    assert stage.await_args.kwargs["discovery_run_id"] == "target"
    assert stage.await_args.kwargs["force"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("identity,status,email,category", [
    ("validated", "completed", True, 1), ("validated", "completed", False, 2),
    ("review", "review", True, 3), ("rejected", "review", False, 4),
])
async def test_qualification_categories_preserve_evidence(state, identity, status, email, category):
    from rflow.qualification import qualify_discovery
    company = await state.add_company(Company(name="Example Clinic", domain="clinic.test"))
    target = await state.start_run("discover")
    await state.record_discovery_source(company, target, "dentists", "https://clinic.test",
                                        "fake", "Example Clinic", "", "review", "Praha")
    profile = await state.start_run("profile", params={"discovery_run_id": target})
    attempt = await state.start_profile_attempt(company, profile)
    url = "https://clinic.test/contact"
    finding = {"kind": "email" if email else "phone",
               "value": "info@clinic.test" if email else example_phone(), "evidence_url": url}
    await state.add_observations([{"company_id": company, "signal_code": "BUSINESS_CONTACT",
                                  "collector": "profile", "value_text": json.dumps(finding),
                                  "evidence_url": url, "confidence": 1.0}], run_id=profile)
    await state.complete_profile_attempt(attempt, status=status, reachable=True,
                                        identity_status=identity, contact_count=1,
                                        source_url="https://clinic.test", error="")
    row = qualify_discovery(state.db_path, target)[0]
    assert row["category"] == category
    assert row["contacts"][0]["source_url"] == url and row["contacts"][0]["acquired_at"]


@pytest.mark.asyncio
async def test_explicit_signal_confirmation_does_not_seed_or_update_other_signals(state):
    async with state._connect() as db:
        await db.execute("DELETE FROM signal_codes WHERE code='BUSINESS_CONTACT'")
        await db.commit()
    before = await state.get_signal_codes()
    assert await seed_signal_catalog(state, codes={"BUSINESS_CONTACT"}) == 1
    after = await state.get_signal_codes()
    assert [r for r in after if r["code"] != "BUSINESS_CONTACT"] == before
    assert next(r for r in after if r["code"] == "BUSINESS_CONTACT")["status"] == "proposed"
    with pytest.raises(ValueError):
        await seed_signal_catalog(state, codes={"UNKNOWN_SIGNAL"})
    assert await state.get_signal_codes() == after


def test_signals_cli_seeds_only_explicitly_selected_codes(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from rflow.cli import cmd_signals
    monkeypatch.setattr(StateManager, "init_db", AsyncMock())
    monkeypatch.setattr(StateManager, "set_signal_status", AsyncMock(return_value=True))
    seed = AsyncMock()
    monkeypatch.setattr("rflow.signals.seed_signal_catalog", seed)
    cmd_signals(SimpleNamespace(confirm="BUSINESS_CONTACT", reject=""))
    assert seed.await_args.kwargs == {"codes": {"BUSINESS_CONTACT"}}
