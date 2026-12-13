"""Phase-2 paid-call safety tests (defects 1-7 from the cost audit).

Temp DBs and fake providers only. No live Reoon/API requests.
"""

from __future__ import annotations

import asyncio
import sqlite3

import pytest
import pytest_asyncio

from rflow.company_intelligence import (
    EMAIL_CATCH_ALL_UNKNOWN,
    EMAIL_NOT_VERIFIED_CAP,
    EMAIL_SUPPRESSED,
    EMAIL_TEMPORARY_ERROR,
    EMAIL_VERIFIED,
    GATE_APPROVED,
    GATE_MANUAL_REVIEW,
    ProviderBudgetExhausted,
)
from rflow.integrations.email_verifier_providers import VerificationResult
from rflow.models import Company
from rflow.phase2_batch import BudgetedProvider, Phase2BatchRunner
from rflow.state import StateManager
from tests.test_company_intelligence_phase2 import (
    ICP,
    T0,
    FakeEmailProvider,
    FakeFetcher,
    company,
    mx_ok,
    research,
    std_pages,
    vres,
)


@pytest_asyncio.fixture()
async def state(tmp_path):
    sm = StateManager(db_path=str(tmp_path / "safety.db"))
    await sm.init_db()
    return sm


def evh_count(sm) -> int:
    conn = sqlite3.connect(sm.db_path)
    try:
        return conn.execute("SELECT count(*) FROM email_verification_history").fetchone()[0]
    finally:
        conn.close()


def hist_count(sm, table) -> int:
    conn = sqlite3.connect(sm.db_path)
    try:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


async def seed_evh(sm, email, *, state_, result="verified", provider="reoon",
                   checked="2026-12-12T00:00:00+00:00",
                   expires="2026-12-20T00:00:00+00:00", evh_id="evh-prior-1",
                   response_json=None):
    await sm.save_email_verification_history(
        id=evh_id, company_id="co1", prospect_id="",
        email_original=email, email_normalized=email,
        discovery_source="reverification_2026-12-12",
        verification_provider=provider,
        verification_state=state_, verification_result=result,
        confidence=0.0,
        provider_response_json=response_json or "{}",
        error_details="", checked_at=checked, expires_at=expires)


class ExplodingProvider:
    name = "exploding"

    def __init__(self):
        self.calls = []

    async def verify(self, email):
        self.calls.append(email)
        raise AssertionError("provider must not be invoked")


class RaisingProvider:
    name = "raising"

    def __init__(self):
        self.calls = []

    async def verify(self, email):
        self.calls.append(email)
        raise RuntimeError("provider outage")


def unknown_vres(email):
    return VerificationResult(
        email=email, status="unknown", catch_all=False,
        provider_response={"status": "unknown", "catch_all": False})




# ── Defect 1: EVH reuse ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_fresh_verified_evh_reused_without_provider_call(state):
    await seed_evh(state, "info@firma.cz", state_="provider_verified")
    before = evh_count(state)
    provider = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    result = await research(state, company(), std_pages("<p>info@firma.cz</p>"), provider)
    assert provider.calls == []
    assert result["external_calls"]["provider_calls"] == 0
    assert result["external_calls"]["evh_reused"] == 1
    contact = result["contacts"][0]
    assert contact["outcome_class"] == "evh_reused"
    assert contact["email_state"] == EMAIL_VERIFIED
    assert contact["email_verification_ref"] == "evh-prior-1"  # original row linked
    assert evh_count(state) == before  # no duplicate EVH row created
    assert result["decision"] == GATE_APPROVED


@pytest.mark.asyncio
async def test_fresh_risky_evh_reused_as_catchall_never_verified(state):
    await seed_evh(state, "info@firma.cz", state_="risky", result="risky")
    provider = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    result = await research(state, company(), std_pages("<p>info@firma.cz</p>"), provider)
    assert provider.calls == []
    assert result["contacts"][0]["email_state"] == EMAIL_CATCH_ALL_UNKNOWN
    assert result["decision"] == GATE_MANUAL_REVIEW


@pytest.mark.asyncio
async def test_stale_evh_not_reused(state):
    await seed_evh(state, "info@firma.cz", state_="provider_verified",
                   checked="2026-11-01T00:00:00+00:00",
                   expires="2026-12-01T00:00:00+00:00")  # expired before T0
    provider = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    result = await research(state, company(), std_pages("<p>info@firma.cz</p>"), provider)
    assert provider.calls == ["info@firma.cz"]
    assert result["external_calls"]["evh_reused"] == 0


@pytest.mark.asyncio
async def test_unknown_evh_never_reused_as_verified(state):
    await seed_evh(state, "info@firma.cz", state_="unknown", result="unknown",
                   expires=None)
    provider = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    result = await research(state, company(), std_pages("<p>info@firma.cz</p>"), provider)
    assert provider.calls == ["info@firma.cz"]
    assert result["contacts"][0]["outcome_class"] == "provider_response"


# ── Defect 1/2 precedence: suppression & hard bounce never reach Reoon ────

@pytest.mark.asyncio
async def test_suppressed_address_never_reaches_provider(state):
    await seed_evh(state, "info@firma.cz", state_="provider_verified")  # reuse must lose
    await state.add_suppression("address", "info@firma.cz", "manual")
    provider = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    result = await research(state, company(), std_pages("<p>info@firma.cz</p>"), provider)
    assert provider.calls == []
    assert result["contacts"][0]["email_state"] == EMAIL_SUPPRESSED
    assert result["contacts"][0]["outcome_class"] == "preprovider_not_invoked"


@pytest.mark.asyncio
async def test_hard_bounced_address_never_reaches_provider(state):
    conn = sqlite3.connect(state.db_path)
    conn.execute(
        "INSERT INTO actions (id, action_type, agent, details_json, created_at, environment) "
        "VALUES ('b1', 'bounce', 'handler', ?, '2026-12-01 10:00:00', 'production')",
        ('{"prospect": "info@firma.cz", "bounce_class": "hard"}',))
    conn.commit(); conn.close()
    provider = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    result = await research(state, company(), std_pages("<p>info@firma.cz</p>"), provider)
    assert provider.calls == []
    assert result["contacts"][0]["email_state"] == "INVALID"
    assert result["external_calls"]["provider_calls"] == 0


# ── Defect 2: provider-call accounting ─────────────────────────────────────

@pytest.mark.asyncio
async def test_counter_excludes_company_cache_hits(state):
    provider = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    await research(state, company(), std_pages("<p>info@firma.cz</p>"), provider)
    assert provider.calls == ["info@firma.cz"]
    r2 = await research(state, company(), std_pages("<p>info@firma.cz</p>"), provider,
                        now=T0 + __import__("datetime").timedelta(days=1))
    assert r2["cached"] is True
    assert r2["external_calls"]["provider_calls"] == 0
    assert provider.calls == ["info@firma.cz"]


@pytest.mark.asyncio
async def test_counter_reflects_actual_invocations_and_outcomes(state):
    # provider returns None -> invoked once, exception-class outcome
    provider = FakeEmailProvider({})
    result = await research(state, company(), std_pages("<p>info@firma.cz</p>"), provider)
    assert provider.calls == ["info@firma.cz"]
    assert result["external_calls"]["provider_calls"] == 1
    assert result["external_calls"]["provider_exceptions"] == 1
    assert result["contacts"][0]["outcome_class"] == "provider_exception"


@pytest.mark.asyncio
async def test_counter_unknown_response_classified(state):
    provider = FakeEmailProvider({"info@firma.cz": unknown_vres("info@firma.cz")})
    result = await research(state, company(), std_pages("<p>info@firma.cz</p>"), provider)
    assert result["external_calls"]["provider_calls"] == 1
    assert result["external_calls"]["provider_unknown_responses"] == 1
    assert result["external_calls"]["provider_responses"] == 0
    assert result["contacts"][0]["outcome_class"] == "provider_unknown_response"




# ── Defect 3: candidate cap ────────────────────────────────────────────────

FIVE = ("aaa@firma.cz", "bbb@firma.cz", "ccc@firma.cz", "ddd@firma.cz", "eee@firma.cz")


@pytest.mark.asyncio
async def test_candidate_cap_enforced_before_provider(state):
    body = "".join(f"<p>{e}</p>" for e in FIVE)
    provider = FakeEmailProvider({e: vres(e) for e in FIVE})
    result = await research(state, company(), std_pages(body), provider,
                            max_verify_candidates=2)
    assert len(provider.calls) == 2
    assert result["external_calls"]["provider_calls"] == 2
    assert result["external_calls"]["skipped_cap"] == 3
    skipped = [c for c in result["contacts"] if c["outcome_class"] == "skipped_cap"]
    assert len(skipped) == 3
    assert all(c["email_state"] == EMAIL_NOT_VERIFIED_CAP for c in skipped)
    # skipped candidates are audited in CDH, not silently dropped
    rows = await state.list_contact_discoveries(company_id="co1")
    assert {r["email_normalized"] for r in rows} == set(FIVE)


@pytest.mark.asyncio
async def test_cap_selection_matches_discover_preview(state):
    body = "".join(f"<p>{e}</p>" for e in FIVE)
    preview = await research(state, company(), std_pages(body), ExplodingProvider(),
                             max_verify_candidates=2, discover_only=True)
    provider = FakeEmailProvider({e: vres(e) for e in FIVE})
    result = await research(state, company(), std_pages(body), provider,
                            max_verify_candidates=2)
    assert sorted(provider.calls) == sorted(preview["selected_emails"])


# ── Defect 4: discover-only mode ───────────────────────────────────────────

@pytest.mark.asyncio
async def test_discover_only_zero_provider_calls_and_zero_writes(state):
    exploding = ExplodingProvider()
    result = await research(state, company(), std_pages("<p>info@firma.cz</p>"),
                            exploding, discover_only=True)
    assert exploding.calls == []
    assert result["discover_only"] is True
    assert result["decision"] is None
    assert result["expected_provider_calls_upper_bound"] == 1
    assert result["writes_performed"] == []
    for table in ("email_verification_history", "company_verification_history",
                  "contact_discovery_history", "company_quality_gate_history"):
        assert hist_count(state, table) == 0


# ── Defect 5: CVH cache poisoning ──────────────────────────────────────────

@pytest.mark.asyncio
async def test_temporary_error_does_not_poison_cache(state):
    provider = RaisingProvider()
    result = await research(state, company(), std_pages("<p>info@firma.cz</p>"), provider)
    assert result["contacts"][0]["email_state"] == EMAIL_TEMPORARY_ERROR
    assert result["persisted"]["company_verification"] is False
    assert result["persisted"]["quality_gate"] is False
    assert hist_count(state, "company_verification_history") == 0
    assert hist_count(state, "company_quality_gate_history") == 0
    assert evh_count(state) == 1  # diagnostic EVH preserved


@pytest.mark.asyncio
async def test_successful_retry_after_provider_outage(state):
    pages = std_pages("<p>info@firma.cz</p>")
    await research(state, company(), pages, RaisingProvider())
    assert hist_count(state, "company_verification_history") == 0
    healthy = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    result = await research(state, company(), pages, healthy,
                            reconcile_uncertain=True)
    assert healthy.calls == ["info@firma.cz"]
    assert result["decision"] == GATE_APPROVED
    assert result["persisted"]["company_verification"] is True
    assert hist_count(state, "company_verification_history") == 1


# ── Defect 6: uncertain outcomes require reconciliation ────────────────────

@pytest.mark.asyncio
async def test_uncertain_outcome_blocks_blind_retry(state):
    pages = std_pages("<p>info@firma.cz</p>")
    await research(state, company(), pages, RaisingProvider())
    retry = FakeEmailProvider({"info@firma.cz": vres("info@firma.cz")})
    result = await research(state, company(), pages, retry)  # reconcile off (default)
    assert retry.calls == []  # no blind re-invocation
    contact = result["contacts"][0]
    assert contact["outcome_class"] == "blocked_pending_reconciliation"
    assert contact["email_state"] == EMAIL_TEMPORARY_ERROR




# ── Defect 7: batch runner ─────────────────────────────────────────────────

async def add_company_row(sm, domain="firma.cz", name="Firma s.r.o."):
    return await sm.add_company(Company(
        name=name, domain=domain, website=f"https://{domain}",
        industry="Dental clinics"))


def site_pages(domain, name, contact_body):
    from tests.test_company_intelligence_phase2 import page as _page
    home = _page(f"{name} — Fictional Company 151",
                 f"<h1>{name}</h1><p>Fictional Company 151. Objednávání pacientů online.</p>"
                 '<a href="/kontakt">Kontakt</a>')
    return {
        f"https://{domain}": (200, home),
        f"https://{domain}/kontakt": (200, _page("Kontakt", contact_body)),
    }


def make_runner(sm, allowlist, delegate, *, budget=10, cap=3, ledger=None, approved_emails=None, **kw):
    return Phase2BatchRunner(
        sm,
        company_allowlist=allowlist,
        max_companies=len(allowlist),
        max_provider_calls=budget,
        max_candidates_per_company=cap,
        ledger_path=ledger,
        email_provider=delegate,
        fetcher=kw.pop("fetcher", None),
        mx_checker=mx_ok,
        icp_industries=ICP,
        approved_emails=approved_emails,
        **kw,
    )


@pytest.mark.asyncio
async def test_runner_budget_blocks_at_exact_limit(state):
    cid = await add_company_row(state)
    body = "".join(f"<p>{e}</p>" for e in FIVE)
    delegate = FakeEmailProvider({e: vres(e) for e in FIVE})
    runner = make_runner(state, [cid], delegate, budget=2, cap=3,
                         approved_emails={cid: list(FIVE)},
                         fetcher=FakeFetcher(site_pages("firma.cz", "Firma s.r.o.", body)))
    summary = await runner.run()
    assert summary["halted"] is True
    assert summary["halt_reason"] == "provider_budget_exhausted"
    assert summary["provider_calls_used"] == 2
    assert len(delegate.calls) == 2
    events = [e["event"] for e in runner.ledger]
    assert "budget_exhausted" in events and "company_interrupted" in events


@pytest.mark.asyncio
async def test_runner_resume_without_duplicate_paid_calls(state, tmp_path):
    cid = await add_company_row(state)
    body = "<p>info@firma.cz</p><p>objednani@firma.cz</p>"
    fetcher = FakeFetcher(site_pages("firma.cz", "Firma s.r.o.", body))
    ledger = str(tmp_path / "ledger.jsonl")
    first = FakeEmailProvider({
        "info@firma.cz": vres("info@firma.cz"),
        "objednani@firma.cz": vres("objednani@firma.cz")})
    runner1 = make_runner(state, [cid], first, budget=1, cap=2,
                          approved_emails={cid: ["info@firma.cz", "objednani@firma.cz"]},
                          ledger=ledger, fetcher=fetcher)
    s1 = await runner1.run()
    assert s1["halted"] is True and len(first.calls) == 1
    assert hist_count(state, "company_verification_history") == 0

    second = FakeEmailProvider({
        "info@firma.cz": vres("info@firma.cz"),
        "objednani@firma.cz": vres("objednani@firma.cz")})
    runner2 = make_runner(state, [cid], second, budget=10, cap=2,
                          approved_emails={cid: ["info@firma.cz", "objednani@firma.cz"]},
                          ledger=ledger, fetcher=fetcher)
    s2 = await runner2.run()
    assert s2["halted"] is False
    # the already-verified candidate was reused, not re-billed
    assert set(second.calls) == {"info@firma.cz", "objednani@firma.cz"} - set(first.calls)
    assert len(set(first.calls + second.calls)) == 2
    assert hist_count(state, "company_verification_history") == 1


@pytest.mark.asyncio
async def test_budgeted_provider_concurrent_calls_never_exceed_budget():
    delegate = FakeEmailProvider({})
    provider = BudgetedProvider(delegate, budget=3)
    results = await asyncio.gather(
        *[provider.verify(f"u{i}@x.cz") for i in range(20)],
        return_exceptions=True,
    )
    assert len(delegate.calls) == 3
    assert provider.used == 3
    exhausted = [r for r in results if isinstance(r, ProviderBudgetExhausted)]
    assert len(exhausted) == 17


@pytest.mark.asyncio
async def test_runner_rejects_expansion_duplicates_and_concurrency(state):
    delegate = FakeEmailProvider({})
    with pytest.raises(ValueError):
        Phase2BatchRunner(state, company_allowlist=["a", "b", "c"],
                          max_companies=2, max_provider_calls=10,
                          email_provider=delegate)
    with pytest.raises(ValueError):
        Phase2BatchRunner(state, company_allowlist=["a", "a"],
                          max_companies=5, max_provider_calls=10,
                          email_provider=delegate)
    with pytest.raises(ValueError):
        Phase2BatchRunner(state, company_allowlist=["a"],
                          max_companies=5, max_provider_calls=10,
                          concurrency=2, email_provider=delegate)
    with pytest.raises(ValueError):
        Phase2BatchRunner(state, company_allowlist=[],
                          max_companies=5, max_provider_calls=10,
                          email_provider=delegate)


@pytest.mark.asyncio
async def test_runner_no_automatic_transition_beyond_allowlist(state):
    ids = []
    pages = {}
    for i, dom in enumerate(("firma.cz", "clinic2.cz", "clinic3.cz")):
        name = f"Firma{i} s.r.o." if i else "Firma s.r.o."
        ids.append(await add_company_row(state, domain=dom, name=name))
        pages.update(site_pages(dom, name, f"<p>info@{dom}</p>"))
    delegate = FakeEmailProvider(
        {f"info@{d}": vres(f"info@{d}") for d in ("firma.cz", "clinic2.cz", "clinic3.cz")})
    approved = {cid: [f"info@{dom}"] for cid, dom in zip(ids, ("firma.cz", "clinic2.cz", "clinic3.cz"))}
    runner = make_runner(state, ids, delegate, budget=10,
                         approved_emails=approved,
                         fetcher=FakeFetcher(pages))
    summary = await runner.run()
    assert [c["company_id"] for c in summary["companies"]] == ids
    assert all(c["status"] == "done" for c in summary["companies"])
    done = [e["company_id"] for e in runner.ledger if e["event"] == "company_done"]
    assert done == ids
    assert hist_count(state, "company_verification_history") == 3


@pytest.mark.asyncio
async def test_runner_dry_run_never_invokes_provider(state):
    cid = await add_company_row(state)
    exploding = ExplodingProvider()
    runner = make_runner(state, [cid], exploding, budget=0,
                         fetcher=FakeFetcher(site_pages("firma.cz", "Firma s.r.o.",
                                                        "<p>info@firma.cz</p>")))
    summary = await runner.run(dry_run=True)
    assert exploding.calls == []
    assert summary["provider_calls_used"] == 0
    assert summary["companies"][0]["status"] == "dry_run_preview"
    assert summary["companies"][0]["expected_provider_calls_upper_bound"] == 1
    assert hist_count(state, "company_verification_history") == 0
    assert evh_count(state) == 0



