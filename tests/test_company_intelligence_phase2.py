"""Phase 2 Company Intelligence tests.

All external dependencies are fakes (page fetcher + e-mail provider +
MX checker); databases are temporary. No real e-mail is sent and no
SMTP probing happens.
"""

import asyncio
import os
import sqlite3
import tempfile
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio

from rflow.company_intelligence import (
    EMAIL_CATCH_ALL_UNKNOWN,
    EMAIL_INVALID,
    EMAIL_SUPPRESSED,
    EMAIL_TEMPORARY_ERROR,
    EMAIL_VERIFIED,
    GATE_APPROVED,
    GATE_APPROVED_WITH_LIMITATIONS,
    GATE_MANUAL_REVIEW,
    GATE_REJECTED,
    GATE_UNKNOWN,
    PageFetch,
    TemporaryDNSError,
    collect_contact_candidates,
    evaluate_quality_gate,
    research_company,
    score_contact_relevance,
    verify_contact_email,
)
from rflow.integrations.email_verifier_providers import VerificationResult
from rflow.models.prospect import Prospect
from rflow.state import StateManager

ICP = ("Dental clinics",)
T0 = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(os.path.join(tmpdir, "test.db"))
        await sm.init_db()
        yield sm


class FakeFetcher:
    def __init__(self, pages):
        self.pages = dict(pages)
        self.calls: list[str] = []

    async def __call__(self, url: str) -> PageFetch:
        self.calls.append(url)
        status, text = self.pages.get(url, (404, ""))
        return PageFetch(url=url, status_code=status, text=text, final_url=url)


class FakeEmailProvider:
    name = "mock"

    def __init__(self, mapping=None, default=None):
        self.mapping = dict(mapping or {})
        self.default = default
        self.calls: list[str] = []

    async def verify(self, email: str):
        self.calls.append(email)
        return self.mapping.get(email, self.default)


def vres(email, status="verified", catch_all=False, raw_status="valid"):
    return VerificationResult(
        email=email, status=status, catch_all=catch_all,
        provider_response={"status": raw_status, "catch_all": catch_all},
    )


async def mx_ok(domain: str):
    return "mx." + domain


def company(**kw):
    base = {
        "id": "co1", "name": "Firma s.r.o.", "domain": "firma.cz",
        "website": "https://firma.cz", "industry": "Dental clinics",
    }
    base.update(kw)
    return base


def page(title, body):
    return f"<html><head><title>{title}</title></head><body>{body}</body></html>"


HOME = page(
    "Firma s.r.o. — Fictional Company 151",
    "<h1>Firma s.r.o.</h1><p>Fictional Company 151. Objednávání pacientů online, "
    "ceník služeb.</p>"
    '<a href="/kontakt">Kontakt</a> <a href="/o-nas">O nás</a>',
)


def std_pages(contact_body):
    return {
        "https://firma.cz": (200, HOME),
        "https://firma.cz/kontakt": (200, page("Kontakt", contact_body)),
        "https://firma.cz/o-nas": (200, page("O nás", "<p>Jsme ordinace.</p>")),
    }


async def add_prospect(sm, email, estatus="risky", first="Jan", last="Novak"):
    return await sm.add_prospect(Prospect(
        first_name=first, last_name=last, title="Owner", company="Firma s.r.o.",
        email=email, email_status=estatus, email_verified=(estatus == "verified"),
        status="new",
    ))


def raw_insert(sm, sql, params):
    conn = sqlite3.connect(sm.db_path)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


async def research(sm, comp, pages, provider, **kw):
    kw.setdefault("mx_checker", mx_ok)
    kw.setdefault("icp_industries", ICP)
    kw.setdefault("now", T0)
    return await research_company(
        sm, comp, fetcher=FakeFetcher(pages), email_provider=provider, **kw
    )



# ── Scenario 1: official website + official e-mail -> APPROVED ──
@pytest.mark.asyncio
async def test_01_official_site_and_email_approved_and_promoted(state):
    pid = await add_prospect(state, "info@firma.cz")
    pages = std_pages("<p>info@firma.cz</p>")
    provider = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    result = await research(state, company(), pages, provider, prospect_id=pid)
    assert result["decision"] == GATE_APPROVED
    assert result["selected_email"] == "info@firma.cz"
    assert result["identity"]["identity_status"] == "verified"
    assert result["identity"]["activity_status"] == "active"
    assert result["promoted_to_verified"] is True
    prospect = await state.get_prospect(pid)
    assert prospect.email_status == "verified" and prospect.email_verified == 1
    # audit rows persisted
    assert await state.get_latest_company_verification(company_id="co1")
    gate = await state.get_latest_quality_gate(company_id="co1")
    assert gate["decision"] == GATE_APPROVED
    discoveries = await state.list_contact_discoveries(company_id="co1")
    assert discoveries and discoveries[0]["email_verification_state"] == EMAIL_VERIFIED


# ── Scenario 2: multiple contacts, best verified one wins ──
@pytest.mark.asyncio
async def test_02_multiple_contacts_best_selected(state):
    body = "<p>Ordinační recepce: info@firma.cz</p><p>Jan Novak jan.novak@firma.cz</p>"
    provider = FakeEmailProvider({
        "info@firma.cz": vres("info@firma.cz", status="risky", catch_all=True, raw_status="catch_all"),
        "jan.novak@firma.cz": vres("jan.novak@firma.cz"),
    })
    result = await research(state, company(), std_pages(body), provider)
    emails = {c["email"]: c for c in result["contacts"]}
    assert set(emails) == {"info@firma.cz", "jan.novak@firma.cz"}
    assert emails["info@firma.cz"]["email_state"] == EMAIL_CATCH_ALL_UNKNOWN
    assert result["decision"] == GATE_APPROVED
    assert result["selected_email"] == "jan.novak@firma.cz"


# ── Scenario 3: company without a public e-mail ──
@pytest.mark.asyncio
async def test_03_no_public_email_manual_review(state):
    provider = FakeEmailProvider(default=vres("x@firma.cz"))
    result = await research(
        state, company(), std_pages("<p>Jen telefon a formulář.</p>"), provider
    )
    assert result["contacts"] == []
    assert result["decision"] == GATE_MANUAL_REVIEW
    assert provider.calls == []  # nothing invented, nothing verified


# ── Scenario 4: catch-all domain ──
@pytest.mark.asyncio
async def test_04_catch_all_never_verified(state):
    provider = FakeEmailProvider({
        "info@firma.cz": vres("info@firma.cz", status="risky", catch_all=True, raw_status="catch_all"),
    })
    result = await research(state, company(), std_pages("<p>info@firma.cz</p>"), provider)
    assert result["contacts"][0]["email_state"] == EMAIL_CATCH_ALL_UNKNOWN
    assert result["decision"] == GATE_MANUAL_REVIEW
    assert result["promoted_to_verified"] is False


# ── Scenario 5: valid role-based contact may be VERIFIED ──
@pytest.mark.asyncio
async def test_05_role_based_verified(state):
    provider = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz", raw_status="safe")})
    result = await research(state, company(), std_pages("<p>info@firma.cz</p>"), provider)
    contact = result["contacts"][0]
    assert contact["email_state"] == EMAIL_VERIFIED
    assert contact["relevance_category"] == "OFFICIAL_GENERAL_CONTACT"
    assert result["decision"] == GATE_APPROVED


# ── Scenario 6: personal officially published contact ──
@pytest.mark.asyncio
async def test_06_personal_official_contact(state):
    body = "<p>Majitel: Jan Novak — jan.novak@firma.cz</p>"
    provider = FakeEmailProvider({"jan.novak@firma.cz": vres("jan.novak@firma.cz")})
    result = await research(state, company(), std_pages(body), provider)
    contact = result["contacts"][0]
    assert contact["relevance_category"] == "OFFICIAL_PERSONAL_CONTACT"
    assert result["decision"] == GATE_APPROVED


# ── Scenario 7: conflicting sources ──
@pytest.mark.asyncio
async def test_07_conflicting_sources_manual_review(state):
    pages = {
        "https://firma.cz": (200, HOME),
        "https://firma.cz/o-nas": (200, page("O nás", "<p>Jan Novak jan.novak@firma.cz</p>")),
        "https://firma.cz/kontakt": (200, page("Kontakt", "<p>Jan Novak j.novak@firma.cz</p>")),
    }
    provider = FakeEmailProvider(default=None)
    # both providers verified; conflict must still win over positivity
    provider.default = vres("jan.novak@firma.cz")
    result = await research(state, company(), pages, provider)
    cats = {c["relevance_category"] for c in result["contacts"]}
    assert "CONFLICTING_SOURCES" in cats
    assert result["decision"] == GATE_MANUAL_REVIEW



# ── Scenario 8: broken website ──
@pytest.mark.asyncio
async def test_08_broken_website_unknown(state):
    fetcher = FakeFetcher({})  # everything 404
    result = await research_company(
        state, company(), fetcher=fetcher,
        email_provider=FakeEmailProvider(default=vres("x@firma.cz")),
        mx_checker=mx_ok, icp_industries=ICP, now=T0,
    )
    assert result["decision"] == GATE_UNKNOWN
    assert result["identity"]["identity_status"] == "unknown"


# ── Scenario 9: nonexistent company ──
@pytest.mark.asyncio
async def test_09_nonexistent_company_unknown(state):
    ghost = company(id="ghost", name="Neexistující Firma XYZ",
                    domain="neexistujici-xyz.cz",
                    website="https://neexistujici-xyz.cz")
    result = await research_company(
        state, ghost, fetcher=FakeFetcher({}),
        email_provider=FakeEmailProvider(default=None),
        mx_checker=mx_ok, icp_industries=ICP, now=T0,
    )
    assert result["decision"] == GATE_UNKNOWN
    assert result["contacts"] == []


# ── Scenario 10: duplicate company record ──
@pytest.mark.asyncio
async def test_10_duplicate_company_manual_review(state):
    raw_insert(state,
               "INSERT INTO companies (id, name, domain, website, environment) VALUES (?,?,?,?,?)",
               ("co1", "Firma s.r.o.", "firma.cz", "https://firma.cz", state.environment))
    raw_insert(state,
               "INSERT INTO companies (id, name, domain, website, environment) VALUES (?,?,?,?,?)",
               ("co2", "Firma CZ s.r.o.", "www.firma.cz", "https://firma.cz", state.environment))
    provider = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    result = await research(state, company(), std_pages("<p>info@firma.cz</p>"), provider)
    assert result["duplicate_status"] == "duplicate_company"
    assert result["decision"] == GATE_MANUAL_REVIEW


# ── Scenario 11: historical hard bounce wins over provider ──
@pytest.mark.asyncio
async def test_11_hard_bounce_precedence(state):
    import json as _json
    raw_insert(state,
               "INSERT INTO actions (id, action_type, agent, details_json, environment) VALUES (?,?,?,?,?)",
               ("b1", "bounce", "tester",
                _json.dumps({"prospect": "info@firma.cz", "bounce_class": "hard"}),
                state.environment))
    provider = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    result = await research(state, company(), std_pages("<p>info@firma.cz</p>"), provider)
    assert result["contacts"][0]["email_state"] == EMAIL_INVALID
    assert result["decision"] == GATE_REJECTED
    assert provider.calls == []


# ── Scenario 12: suppression wins ──
@pytest.mark.asyncio
async def test_12_suppression_precedence(state):
    await state.add_suppression("address", "info@firma.cz")
    provider = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    result = await research(state, company(), std_pages("<p>info@firma.cz</p>"), provider)
    assert result["contacts"][0]["email_state"] == EMAIL_SUPPRESSED
    assert result["decision"] == GATE_REJECTED
    assert provider.calls == []


# ── Scenario 13: existing first-touch reservation ──
@pytest.mark.asyncio
async def test_13_first_touch_consumed_limitations(state):
    raw_insert(state,
               "INSERT INTO first_touch_reservations (id, environment, normalized_email, state) VALUES (?,?,?,?)",
               ("ft1", state.environment, "info@firma.cz", "sent"))
    provider = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    result = await research(state, company(), std_pages("<p>info@firma.cz</p>"), provider)
    assert result["first_touch_state"] == "sent"
    assert result["decision"] == GATE_APPROVED_WITH_LIMITATIONS
    assert result["promoted_to_verified"] is False


# ── Scenario 14: multiple prospects, same normalized e-mail ──
@pytest.mark.asyncio
async def test_14_multiple_prospects_same_email(state):
    # raw inserts: add_prospect() normalizes/dedupes, but legacy/imported
    # rows can hold case variants of the same normalized address.
    raw_insert(state,
               "INSERT INTO prospects (id, email, email_status, status, environment) VALUES (?,?,?,?,?)",
               ("p-a", "Info@firma.cz", "risky", "new", state.environment))
    raw_insert(state,
               "INSERT INTO prospects (id, email, email_status, status, environment) VALUES (?,?,?,?,?)",
               ("p-b", "info@firma.cz", "risky", "new", state.environment))
    provider = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    result = await research(state, company(), std_pages("<p>info@firma.cz</p>"), provider)
    assert result["duplicate_status"] == "duplicate_prospect_rows"
    assert result["decision"] == GATE_MANUAL_REVIEW



# ── Scenario 15: temporary DNS failure ──
@pytest.mark.asyncio
async def test_15_temporary_dns_error_unknown(state):
    async def flaky_mx(domain):
        raise TemporaryDNSError("NXDOMAIN transient")

    provider = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    result = await research_company(
        state, company(), fetcher=FakeFetcher(std_pages("<p>info@firma.cz</p>")),
        email_provider=provider, mx_checker=flaky_mx,
        icp_industries=ICP, now=T0,
    )
    assert result["contacts"][0]["email_state"] == EMAIL_TEMPORARY_ERROR
    assert result["decision"] == GATE_UNKNOWN
    assert provider.calls == []


# ── Scenario 16: verification provider outage ──
@pytest.mark.asyncio
async def test_16_provider_outage_fail_closed(state):
    provider = FakeEmailProvider(default=None)  # unavailable
    result = await research(state, company(), std_pages("<p>info@firma.cz</p>"), provider)
    assert result["contacts"][0]["email_state"] == EMAIL_TEMPORARY_ERROR
    assert result["decision"] == GATE_UNKNOWN


# ── Scenario 17: official contact e-mail changed ──
@pytest.mark.asyncio
async def test_17_official_email_changed_history_preserved(state):
    p1 = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    r1 = await research(state, company(), std_pages("<p>info@firma.cz</p>"), p1)
    assert r1["selected_email"] == "info@firma.cz"
    assert r1["decision"] == GATE_APPROVED
    p2 = FakeEmailProvider({"objednani@firma.cz": vres("objednani@firma.cz")})
    r2 = await research(
        state, company(), std_pages("<p>objednani@firma.cz</p>"), p2,
        use_cache=False, now=T0 + timedelta(days=1),
    )
    assert r2["selected_email"] == "objednani@firma.cz"
    rows = await state.list_contact_discoveries(company_id="co1")
    seen = {r["email_normalized"] for r in rows}
    assert {"info@firma.cz", "objednani@firma.cz"} <= seen  # history preserved


# ── Scenario 18: expiry + cache (no repeated provider cost) ──
@pytest.mark.asyncio
async def test_18_cache_and_expiry(state):
    provider = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    fetcher_pages = std_pages("<p>info@firma.cz</p>")
    r1 = await research(state, company(), fetcher_pages, provider, now=T0)
    assert r1["cached"] is False and len(provider.calls) == 1
    r2 = await research(state, company(), fetcher_pages, provider,
                        now=T0 + timedelta(days=1))
    assert r2["cached"] is True
    assert r2["external_calls"]["page_fetches"] == 0
    assert r2["external_calls"]["provider_calls"] == 0
    assert len(provider.calls) == 1  # no repeated paid verification
    r3 = await research(state, company(), fetcher_pages, provider,
                        now=T0 + timedelta(days=31))
    assert r3["cached"] is False
    assert len(provider.calls) == 2  # expired -> re-verified


# ── Scenario 19: parallel processing ──
@pytest.mark.asyncio
async def test_19_parallel_research(state):
    pages_a = std_pages("<p>info@firma.cz</p>")
    comp_b = company(id="co2", name="Jina Firma s.r.o.", domain="jina.cz",
                     website="https://jina.cz")
    home_b = page("Jina Firma s.r.o. — Fictional Company 151",
                  "<h1>Jina Firma</h1><p>Fictional Company 151, ceník.</p>"
                  '<a href="/kontakt">Kontakt</a>')
    pages_b = {
        "https://jina.cz": (200, home_b),
        "https://jina.cz/kontakt": (200, page("Kontakt", "<p>info@jina.cz</p>")),
    }
    provider = FakeEmailProvider({
        "info@firma.cz": vres("info@firma.cz"),
        "info@jina.cz": vres("info@jina.cz"),
    })
    # separate fetchers per company, shared provider/state
    results = await asyncio.gather(
        research_company(state, company(), fetcher=FakeFetcher(pages_a),
                         email_provider=provider, mx_checker=mx_ok,
                         icp_industries=ICP, now=T0),
        research_company(state, comp_b, fetcher=FakeFetcher(pages_b),
                         email_provider=provider, mx_checker=mx_ok,
                         icp_industries=ICP, now=T0),
    )
    assert [r["decision"] for r in results] == [GATE_APPROVED, GATE_APPROVED]
    assert await state.get_latest_quality_gate(company_id="co1")
    assert await state.get_latest_quality_gate(company_id="co2")


# ── Scenario 20: environment isolation ──
@pytest.mark.asyncio
async def test_20_environment_isolation(tmp_path):
    async def make_env(name):
        sm = StateManager(str(tmp_path / f"{name}.db"),
                          environment="test", test_root=tmp_path)
        await sm.init_db()
        return sm

    sm_a = await make_env("a")
    sm_b = await make_env("b")
    pages = std_pages("<p>info@firma.cz</p>")
    provider = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    ra = await research(sm_a, company(), pages, provider)
    assert ra["decision"] == GATE_APPROVED
    # suppress only in A; B must stay APPROVED and see no A rows
    await sm_a.add_suppression("address", "info@firma.cz")
    rb = await research(sm_b, company(), pages, provider)
    assert rb["decision"] == GATE_APPROVED
    assert await sm_b.list_contact_discoveries(email_normalized="info@firma.cz")
    rows_b = await sm_b.list_contact_discoveries(company_id="co1")
    assert rows_b and all(r["environment"] == "test" for r in rows_b)
    # fresh research in A now rejects, B unaffected
    ra2 = await research(sm_a, company(), pages, provider, use_cache=False)
    assert ra2["decision"] == GATE_REJECTED
    rb2 = await research(sm_b, company(), pages, provider)
    assert rb2["decision"] == GATE_APPROVED


# ── Units: no invented addresses, relevance categories, precedence ──
def test_no_invented_emails_from_pages():
    pages = [PageFetch("https://firma.cz", 200, page("Firma", "<p>Žádný e-mail.</p>"), "https://firma.cz")]
    assert collect_contact_candidates(pages, company_domain="firma.cz") == {}


def test_relevance_categories():
    cat, score, _ = score_contact_relevance(
        "info@firma.cz", source_type="official_contact_page", company_domain="firma.cz")
    assert cat == "OFFICIAL_GENERAL_CONTACT" and score >= 50
    cat, score, _ = score_contact_relevance(
        "jan.novak@firma.cz", source_type="official_team_page",
        company_domain="firma.cz", person_hint="Jan Novak")
    assert cat == "OFFICIAL_PERSONAL_CONTACT"
    cat, score, _ = score_contact_relevance(
        "info@firma.cz", source_type="third_party_listing", company_domain="firma.cz")
    assert cat == "THIRD_PARTY_LISTING" and score < 50


def test_gate_pure_cases():
    decision, _, _ = evaluate_quality_gate(
        identity_status="verified", activity_status="active",
        relevance_status="relevant",
        best_contact={"email_state": EMAIL_VERIFIED,
                      "relevance_category": "THIRD_PARTY_LISTING",
                      "relevance_score": 30})
    assert decision == GATE_APPROVED_WITH_LIMITATIONS
    decision, _, _ = evaluate_quality_gate(
        identity_status="verified", activity_status="active",
        relevance_status="relevant", best_contact=None, suppressed=True)
    assert decision == GATE_REJECTED


@pytest.mark.asyncio
async def test_verify_disposable_and_provider_none():
    res = await verify_contact_email(
        "user12@mailinator.com", provider=FakeEmailProvider(default=vres("user12@mailinator.com")),
        mx_checker=mx_ok)
    assert res["state"] == EMAIL_INVALID
    res = await verify_contact_email(
        "info@firma.cz", provider=None, mx_checker=mx_ok)
    assert res["state"] == EMAIL_TEMPORARY_ERROR


@pytest.mark.asyncio
async def test_sender_quality_gate_blocks(state):
    from rflow.agents.sender import Sender

    sender = Sender.__new__(Sender)
    sender.state = state
    prospect = SimpleNamespace(id="p1", company_id="co1")
    assert await sender._quality_gate_blocks(prospect) is True  # missing gate -> blocked (universal)
    await state.save_company_quality_gate_history(
        id="g1", company_id="co1", prospect_id="p1", decision="REJECTED",
        checked_at=T0.isoformat())
    assert await sender._quality_gate_blocks(prospect) is True
    await state.save_company_quality_gate_history(
        id="g2", company_id="co1", prospect_id="p1", decision="APPROVED",
        checked_at=datetime(2026, 12, 14, tzinfo=UTC).isoformat())
    assert await sender._quality_gate_blocks(prospect) is False


@pytest.mark.asyncio
async def test_promotion_flag_false_for_missing_prospect(state):
    # Gate may APPROVE, but the promotion flag must stay False when the
    # prospect row does not exist (UPDATE would silently no-op).
    pages = std_pages("<p>info@firma.cz</p>")
    provider = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    result = await research(
        state, company(), pages, provider, prospect_id="nonexistent-prospect")
    assert result["decision"] == GATE_APPROVED
    assert result["promoted_to_verified"] is False
    # Gate/history still persisted; no prospect row was created.
    assert await state.get_latest_quality_gate(company_id="co1")
    assert await state.get_prospect("nonexistent-prospect") is None


@pytest.mark.asyncio
async def test_http_page_fetcher_sends_rflow_user_agent(monkeypatch):
    # The fallback httpx branch must send the rFlow identification
    # headers (some official sites WAF-block the default python-httpx UA).
    import httpx as _httpx

    from rflow.company_intelligence import http_page_fetcher

    captured = {}

    class _Resp:
        status_code = 200
        text = "<html>ok</html>"
        url = "https://firma.cz/"

    class _FakeClient:
        def __init__(self, **kw):
            captured["client_kw"] = kw

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, headers=None, **kw):
            captured["url"] = url
            captured["headers"] = headers
            return _Resp()

    monkeypatch.setattr(_httpx, "AsyncClient", _FakeClient)
    page = await http_page_fetcher("https://firma.cz/")
    assert page.status_code == 200
    assert captured["headers"]["User-Agent"] == "rFlow-CompanyResearch/1.0"



