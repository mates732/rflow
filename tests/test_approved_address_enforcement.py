"""Approved-address allowlist enforcement tests (company-bound, fail-closed).

Scope: exactly the operator-approved pairs for the four-contact Phase 2
batch. Temp DBs + fake providers/fetchers only — no Reoon, no production
DB, no SMTP, no real addresses ever contacted.
"""

from __future__ import annotations

import json

import pytest
import pytest_asyncio

from rflow.company_intelligence import (
    EMAIL_NOT_OPERATOR_APPROVED,
    EMAIL_SUPPRESSED,
    EMAIL_VERIFIED,
    research_company,
    validate_approved_emails,
)
from rflow.phase2_batch import Phase2BatchRunner
from rflow.state import StateManager
from tests.test_company_intelligence_phase2 import (
    ICP,
    T0,
    FakeEmailProvider,
    FakeFetcher,
    add_prospect,
    company,
    mx_ok,
    page,
    research,
    std_pages,
    vres,
)
from tests.test_phase2_paid_call_safety import (
    ExplodingProvider,
    add_company_row,
    evh_count,
    make_runner,
    seed_evh,
    site_pages,
)

# The four operator-approved (company_id, email) pairs under enforcement.
PROD_MAP = {
    "c875793f79ea": ["info@firma94.cz"],
    "d1fddf4caf38": ["info@firma109.cz", "user1@seznam.cz"],
    "ffb74b3e7d3a": ["info@firma31.cz"],
}
EXCLUDED_PARNIK = [
    "bonk@firma94.cz",
    "lenka@firma94.cz",
    "vanessa@firma94.cz",
]


def prod_pages(domain, contact_emails):
    body = "".join(f"<p>{e}</p>" for e in contact_emails)
    return {
        f"https://{domain}": (200, page(
            f"{domain} — ordinace",
            f"<h1>{domain}</h1><p>Fictional Company 151. Objednávání pacientů online.</p>"
            '<a href="/kontakt">Kontakt</a>')),
        f"https://{domain}/kontakt": (200, page("Kontakt", body)),
    }


def prod_company(cid, domain):
    return company(id=cid, domain=domain, website=f"https://{domain}")


@pytest_asyncio.fixture()
async def state(tmp_path):
    sm = StateManager(db_path=str(tmp_path / "enforce.db"))
    await sm.init_db()
    return sm


# ── 1. The four production pairs pass the filter (discover + paid) ─────────

@pytest.mark.asyncio
async def test_four_production_pairs_selected_in_discover_only(state):
    cases = [
        ("c875793f79ea", "firma94.cz",
         ["info@firma94.cz", *EXCLUDED_PARNIK],
         ["info@firma94.cz"], EXCLUDED_PARNIK),
        ("d1fddf4caf38", "firma109.cz",
         ["info@firma109.cz", "user1@seznam.cz", "kontakt@example.com"],
         ["info@firma109.cz", "user1@seznam.cz"], ["kontakt@example.com"]),
        ("ffb74b3e7d3a", "firma31.cz",
         ["info@firma31.cz"], ["info@firma31.cz"], []),
    ]
    for cid, domain, found, approved, blocked in cases:
        result = await research(
            state, prod_company(cid, domain), prod_pages(domain, found),
            ExplodingProvider(), discover_only=True, approved_emails=PROD_MAP)
        assert sorted(result["selected_emails"]) == sorted(approved), cid
        assert sorted(result["not_operator_approved_emails"]) == sorted(blocked), cid
        assert result["external_calls"]["provider_calls"] == 0
        assert result["external_calls"]["not_operator_approved"] == len(blocked)
        by_email = {c["email"]: c for c in result["candidates"]}
        for addr in blocked:
            assert by_email[addr]["operator_approved"] is False
            assert by_email[addr]["skip_reason"] == "not_operator_approved"
        for addr in approved:
            assert by_email[addr]["operator_approved"] is True
            assert by_email[addr]["selected"] is True


@pytest.mark.asyncio
async def test_four_production_pairs_paid_calls_exactly_approved(state):
    # Nusle: both approved addresses reach the (fake) provider; the
    # example.com placeholder on the same page never does.
    provider = FakeEmailProvider({
        "info@firma109.cz": vres("info@firma109.cz"),
        "user1@seznam.cz": vres("user1@seznam.cz"),
        "kontakt@example.com": vres("kontakt@example.com"),
    })
    pages = prod_pages("firma109.cz", [
        "info@firma109.cz", "user1@seznam.cz", "kontakt@example.com"])
    result = await research(
        state, prod_company("d1fddf4caf38", "firma109.cz"), pages, provider,
        approved_emails=PROD_MAP)
    assert sorted(provider.calls) == ["info@firma109.cz", "user1@seznam.cz"]
    by_email = {c["email"]: c for c in result["contacts"]}
    assert by_email["kontakt@example.com"]["email_state"] == EMAIL_NOT_OPERATOR_APPROVED
    assert by_email["kontakt@example.com"]["outcome_class"] == "not_operator_approved"
    assert result["external_calls"]["not_operator_approved"] == 1


# ── 2-8. Company binding & excluded addresses ───────────────────────────────

@pytest.mark.asyncio
async def test_company_bound_approval_accepted_only_for_own_company(state):
    # info@firma109.cz is approved under d1fddf4caf38 only; discovered on
    # the Parník site it must be blocked there.
    provider = FakeEmailProvider({"info@firma109.cz": vres("info@firma109.cz")})
    pages = prod_pages("firma94.cz", ["info@firma109.cz"])
    result = await research(
        state, prod_company("c875793f79ea", "firma94.cz"), pages, provider,
        approved_emails=PROD_MAP)
    assert provider.calls == []
    assert result["contacts"][0]["email_state"] == EMAIL_NOT_OPERATOR_APPROVED


@pytest.mark.asyncio
async def test_wrong_company_key_blocks_all(state):
    # Map exists but has no entry for this company -> nothing is approved.
    provider = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    result = await research(
        state, company(id="co2"), std_pages("<p>info@firma.cz</p>"), provider,
        approved_emails={"co1": ["info@firma.cz"]})
    assert provider.calls == []
    assert result["contacts"][0]["email_state"] == EMAIL_NOT_OPERATOR_APPROVED
    # Only not-approved candidates -> no CVH/gate persistence.
    assert result["persisted"]["company_verification"] is False
    assert result["persisted"]["quality_gate"] is False
    assert result["selected_email"] == ""


@pytest.mark.parametrize("excluded", [
    "bonk@firma94.cz",
    "lenka@firma94.cz",
    "vanessa@firma94.cz",
    "kontakt@example.com",
    "unknown.person@nowhere.example",
])
@pytest.mark.asyncio
async def test_excluded_addresses_blocked(state, excluded):
    provider = FakeEmailProvider({excluded: vres(excluded)})
    pages = prod_pages("firma94.cz", [excluded])
    result = await research(
        state, prod_company("c875793f79ea", "firma94.cz"), pages, provider,
        approved_emails=PROD_MAP)
    assert provider.calls == []
    assert result["contacts"][0]["email"] == excluded
    assert result["contacts"][0]["email_state"] == EMAIL_NOT_OPERATOR_APPROVED
    assert result["external_calls"]["provider_calls"] == 0


# ── 9-11. Missing / malformed / empty allowlist fails closed ────────────────

@pytest.mark.parametrize("bad", [
    None,
    [],
    "info@firma.cz",
    {},
    {"": ["info@firma.cz"]},
    {"co1": []},
    {"co1": None},
    {"co1": "info@firma.cz"},
    {"co1": ["not-an-email"]},
    {"co1": [""]},
    {"co1": [12345]},
])
def test_validate_approved_emails_rejects_bad_shapes(bad):
    with pytest.raises(ValueError):
        validate_approved_emails(bad)


def test_validate_approved_emails_normalizes():
    out = validate_approved_emails({"co1": [" Info@Firma.CZ "]})
    assert out == {"co1": frozenset({"info@firma.cz"})}


@pytest.mark.asyncio
async def test_missing_allowlist_blocks_paid_runner(state):
    cid = await add_company_row(state)
    delegate = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    runner = make_runner(state, [cid], delegate,
                         fetcher=FakeFetcher(site_pages(
                             "firma.cz", "Firma s.r.o.", "<p>info@firma.cz</p>")))
    with pytest.raises(ValueError):
        await runner.run()
    assert delegate.calls == []


@pytest.mark.asyncio
async def test_allowlist_keys_must_exactly_equal_batch_allowlist(state):
    cid = await add_company_row(state)
    delegate = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    for bad_map in (
        {"someone-else": ["info@firma.cz"]},
        {cid: ["info@firma.cz"], "extra-company": ["x@firma.cz"]},
    ):
        runner = make_runner(state, [cid], delegate, approved_emails=bad_map,
                             fetcher=FakeFetcher(site_pages(
                                 "firma.cz", "Firma s.r.o.", "<p>info@firma.cz</p>")))
        with pytest.raises(ValueError):
            await runner.run()
    assert delegate.calls == []


@pytest.mark.asyncio
async def test_malformed_allowlist_no_fetch_no_provider(state):
    fetcher = FakeFetcher(std_pages("<p>info@firma.cz</p>"))
    provider = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    with pytest.raises(ValueError):
        await research_company(
            state, company(), fetcher=fetcher, email_provider=provider,
            mx_checker=mx_ok, icp_industries=ICP, now=T0,
            approved_emails={"co1": ["bogus"]})
    assert fetcher.calls == []
    assert provider.calls == []
    with pytest.raises(ValueError):
        await research_company(
            state, company(), fetcher=fetcher, email_provider=provider,
            mx_checker=mx_ok, icp_industries=ICP, now=T0,
            approved_emails={})
    assert fetcher.calls == [] and provider.calls == []


# ── 12-14. Retry / resume / reconciliation cannot bypass ────────────────────

@pytest.mark.asyncio
async def test_retry_with_reconciliation_cannot_bypass(state):
    pages = std_pages("<p>info@firma.cz</p><p>bonk@firma.cz</p>")
    approved = {"co1": ["info@firma.cz"]}
    p1 = FakeEmailProvider({
        "info@firma.cz": vres("info@firma.cz"),
        "bonk@firma.cz": vres("bonk@firma.cz")})
    await research(state, company(), pages, p1, approved_emails=approved)
    assert p1.calls == ["info@firma.cz"]
    # Explicit retry path: reconciliation on. EVH reuse serves info@;
    # bonk@ stays blocked.
    p2 = FakeEmailProvider({
        "info@firma.cz": vres("info@firma.cz"),
        "bonk@firma.cz": vres("bonk@firma.cz")})
    r2 = await research(state, company(), pages, p2,
                        approved_emails=approved, reconcile_uncertain=True)
    assert p2.calls == []
    by_email = {c["email"]: c for c in r2["contacts"]}
    assert by_email["bonk@firma.cz"]["email_state"] == EMAIL_NOT_OPERATOR_APPROVED


@pytest.mark.asyncio
async def test_resume_cannot_bypass(state, tmp_path):
    cid = await add_company_row(state)
    body = ("<p>info@firma.cz</p><p>objednani@firma.cz</p>"
            "<p>bonk@firma.cz</p>")
    fetcher = FakeFetcher(site_pages("firma.cz", "Firma s.r.o.", body))
    approved = {cid: ["info@firma.cz", "objednani@firma.cz"]}
    ledger = str(tmp_path / "ledger.jsonl")
    first = FakeEmailProvider({e: vres(e) for e in approved[cid] + ["bonk@firma.cz"]})
    runner1 = make_runner(state, [cid], first, budget=1, cap=3,
                          approved_emails=approved, ledger=ledger, fetcher=fetcher)
    s1 = await runner1.run()
    assert s1["halted"] is True and len(first.calls) == 1
    assert "bonk@firma.cz" not in first.calls

    second = FakeEmailProvider({e: vres(e) for e in approved[cid] + ["bonk@firma.cz"]})
    runner2 = make_runner(state, [cid], second, budget=10, cap=3,
                          approved_emails=approved, ledger=ledger, fetcher=fetcher)
    s2 = await runner2.run()
    assert s2["halted"] is False
    assert "bonk@firma.cz" not in second.calls
    assert set(first.calls + second.calls) == set(approved[cid])


@pytest.mark.asyncio
async def test_reconciliation_of_uncertain_evh_cannot_bypass(state):
    # Prior uncertain (TEMPORARY_ERROR) EVH for the *excluded* address:
    # reconcile_uncertain=True must not let it reach the provider.
    await seed_evh(
        state, "bonk@firma.cz", state_="unknown", result="unknown",
        evh_id="evh-unc-1",
        response_json=json.dumps({"email_state": "TEMPORARY_ERROR"}))
    before = evh_count(state)
    provider = FakeEmailProvider({
        "info@firma.cz": vres("info@firma.cz"),
        "bonk@firma.cz": vres("bonk@firma.cz")})
    result = await research(
        state, company(),
        std_pages("<p>info@firma.cz</p><p>bonk@firma.cz</p>"), provider,
        approved_emails={"co1": ["info@firma.cz"]}, reconcile_uncertain=True)
    assert provider.calls == ["info@firma.cz"]
    by_email = {c["email"]: c for c in result["contacts"]}
    assert by_email["bonk@firma.cz"]["email_state"] == EMAIL_NOT_OPERATOR_APPROVED
    # +1 EVH for the approved address only; nothing new for bonk@.
    assert evh_count(state) == before + 1


@pytest.mark.asyncio
async def test_fresh_evh_reuse_cannot_bypass(state):
    # Even a fresh definitive EVH cannot resurrect an unapproved address.
    await seed_evh(state, "bonk@firma.cz", state_="provider_verified")
    before = evh_count(state)
    provider = FakeEmailProvider({"bonk@firma.cz": vres("bonk@firma.cz")})
    result = await research(
        state, company(), std_pages("<p>bonk@firma.cz</p>"), provider,
        approved_emails={"co1": ["info@firma.cz"]})
    assert provider.calls == []
    assert result["contacts"][0]["email_state"] == EMAIL_NOT_OPERATOR_APPROVED
    assert evh_count(state) == before  # no new EVH, no reuse credit


# ── 15-16. Budget & ranking ─────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_excluded_candidate_cannot_reserve_budget(state):
    cid = await add_company_row(state)
    body = "<p>info@firma.cz</p><p>objednani@firma.cz</p>"
    delegate = FakeEmailProvider({
        "info@firma.cz": vres("info@firma.cz"),
        "objednani@firma.cz": vres("objednani@firma.cz")})
    runner = make_runner(state, [cid], delegate, budget=1, cap=3,
                         approved_emails={cid: ["objednani@firma.cz"]},
                         fetcher=FakeFetcher(site_pages(
                             "firma.cz", "Firma s.r.o.", body)))
    summary = await runner.run()
    # The single budget unit went to the approved address; the excluded
    # (higher-ranked) info@ never consumed an attempt.
    assert summary["halted"] is False
    assert delegate.calls == ["objednani@firma.cz"]
    assert summary["provider_calls_used"] == 1
    attempts = [e["email"] for e in runner.ledger if e["event"] == "provider_attempt"]
    assert attempts == ["objednani@firma.cz"]


@pytest.mark.asyncio
async def test_ranking_cannot_substitute_unapproved(state):
    # Cap=1: relevance would pick info@ first; the filter partitions
    # before the cap, so only the approved address can be selected.
    provider = FakeEmailProvider({
        "info@firma.cz": vres("info@firma.cz"),
        "objednani@firma.cz": vres("objednani@firma.cz")})
    result = await research(
        state, company(),
        std_pages("<p>info@firma.cz</p><p>objednani@firma.cz</p>"), provider,
        approved_emails={"co1": ["objednani@firma.cz"]}, max_verify_candidates=1)
    assert provider.calls == ["objednani@firma.cz"]
    assert result["selected_email"] == "objednani@firma.cz"
    by_email = {c["email"]: c for c in result["contacts"]}
    assert by_email["info@firma.cz"]["outcome_class"] == "not_operator_approved"
    assert by_email["info@firma.cz"]["email_state"] == EMAIL_NOT_OPERATOR_APPROVED


# ── 17-18. No provider after validation failure; atomic 4-call budget ───────

@pytest.mark.asyncio
async def test_paid_runner_four_approved_atomic_budget(state):
    ids, pages, mapping, approved = [], {}, {}, {}
    for i, dom in enumerate(("firma.cz", "clinic2.cz")):
        name = f"Firma{i} s.r.o." if i else "Firma s.r.o."
        cid = await add_company_row(state, domain=dom, name=name)
        ids.append(cid)
        pair = [f"info@{dom}", f"objednani@{dom}"]
        approved[cid] = pair
        for e in pair:
            mapping[e] = vres(e)
        pages.update(site_pages(dom, name, "".join(f"<p>{e}</p>" for e in pair)))
    delegate = FakeEmailProvider(mapping)
    runner = make_runner(state, ids, delegate, budget=4, cap=3,
                         approved_emails=approved, fetcher=FakeFetcher(pages))
    summary = await runner.run()
    assert summary["halted"] is False
    assert summary["provider_calls_used"] == 4
    assert sorted(delegate.calls) == sorted(mapping)
    assert summary["companies"][0]["external_calls"]["not_operator_approved"] == 0


@pytest.mark.asyncio
async def test_validation_failure_never_touches_delegate_provider(state):
    cid = await add_company_row(state)
    exploding = ExplodingProvider()
    runner = make_runner(state, [cid], exploding, approved_emails=None,
                         fetcher=FakeFetcher(site_pages(
                             "firma.cz", "Firma s.r.o.", "<p>info@firma.cz</p>")))
    with pytest.raises(ValueError):
        await runner.run()
    assert exploding.calls == []
    assert runner.budgeted_provider is None  # never even wrapped/invoked


# ── 19. Approval never overrides suppression (existing guards unchanged) ────

@pytest.mark.asyncio
async def test_approved_but_suppressed_still_blocked(state):
    await state.add_suppression("address", "info@firma.cz", "manual")
    provider = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    result = await research(
        state, company(), std_pages("<p>info@firma.cz</p>"), provider,
        approved_emails={"co1": ["info@firma.cz"]})
    assert provider.calls == []
    assert result["contacts"][0]["email_state"] == EMAIL_SUPPRESSED
    assert result["contacts"][0]["outcome_class"] == "preprovider_not_invoked"


@pytest.mark.asyncio
async def test_approved_verified_promotes_normally(state):
    pid = await add_prospect(state, "info@firma.cz")
    provider = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    result = await research(
        state, company(), std_pages("<p>info@firma.cz</p>"), provider,
        prospect_id=pid, approved_emails={"co1": ["info@firma.cz"]})
    assert result["selected_email"] == "info@firma.cz"
    assert result["contacts"][0]["email_state"] == EMAIL_VERIFIED
    assert result["promoted_to_verified"] is True
