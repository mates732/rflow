from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio

from sellbird.evidence import build_evidence_package, validate_email_claims
from sellbird.models.company import Company
from sellbird.models.prospect import Prospect
from sellbird.state import StateManager


@pytest_asyncio.fixture
async def state(tmp_path):
    manager = StateManager(str(tmp_path / "evidence.db"))
    await manager.init_db()
    return manager


def sourced_fact(fact_type, value, excerpt, **overrides):
    now = datetime.now(UTC).isoformat()
    fact = {
        "fact_key": fact_type,
        "value": value,
        "classification": "verified",
        "source_url": "https://fictional.example/about",
        "source_title": "About the fictional business",
        "source_excerpt": excerpt,
        "observed_at": now,
        "verified_at": now,
        "confidence": 0.99,
        "source_reliability": "official_primary",
        "source_available": True,
        "is_explicit": True,
        "extraction_method": "direct_page_extraction",
    }
    fact.update(overrides)
    return fact


async def create_company(state, facts, *, name="Fictional Oven"):
    company_id = await state.add_company(
        Company(name=name, domain="fictional.example", website="https://fictional.example")
    )
    await state.record_company_profile(
        company_id, {"name": name}, facts, source="official_website",
        source_url="https://fictional.example/about",
    )
    return company_id


async def package_for(state, facts, *, name="Fictional Oven"):
    company_id = await create_company(state, facts, name=name)
    return company_id, await state.get_company_evidence_package(company_id)


@pytest.mark.asyncio
async def test_direct_current_company_claim_retains_source_evidence(state):
    company_id, package = await package_for(state, [
        sourced_fact("company_name", "Fictional Oven", "Welcome to Fictional Oven."),
        sourced_fact("number_of_branches", 4, "We operate four locations across Testland."),
    ])

    assert len(package["verified_facts"]) == 2
    result = validate_email_claims(
        "a quick question", "Fictional Oven has 4 locations.",
        package, company_name="Fictional Oven",
    )

    assert result["decision"] == "verified"
    claim = result["claims"][0]
    assert claim["validation_result"] == "verified"
    assert claim["supporting_evidence_ids"]
    assert claim["supporting_evidence"][0]["source_url"].startswith("https://")
    assert claim["supporting_evidence"][0]["source_excerpt"]
    assert package["company_id"] == company_id


@pytest.mark.asyncio
async def test_unsupported_claim_is_rejected(state):
    _, package = await package_for(state, [
        sourced_fact("company_name", "Fictional Oven", "Welcome to Fictional Oven."),
    ])

    result = validate_email_claims(
        "online orders", "Your bakery offers online ordering.",
        package, company_name="Fictional Oven",
    )

    assert result["safe_for_automatic_send"] is False
    assert result["claims"][0]["validation_result"] == "unsupported"


def test_incidental_numbers_and_questions_are_not_company_claims():
    package = build_evidence_package(
        [], company_id="company-1", company_domain="fictional.example",
        current_version=0,
    )

    result = validate_email_claims(
        "A quick question",
        "Would this help your team? Step 2 is where we can discuss it.",
        package,
    )

    assert result["claims"] == []


def test_contracted_location_assertion_is_still_validated():
    package = build_evidence_package(
        [], company_id="company-1", company_domain="fictional.example",
        current_version=0,
    )

    result = validate_email_claims(
        "A quick question", "I noticed you're in Testland.",
        package,
    )

    assert result["claims"][0]["validation_result"] == "unsupported"


@pytest.mark.asyncio
async def test_wrong_branch_count_is_contradicted(state):
    _, package = await package_for(state, [
        sourced_fact("number_of_branches", 4, "We operate four locations across Testland."),
    ])

    result = validate_email_claims(
        "locations", "Fictional Oven has 9 locations.",
        package, company_name="Fictional Oven",
    )

    assert result["safe_for_automatic_send"] is False
    assert result["claims"][0]["validation_result"] == "contradicted"


@pytest.mark.asyncio
async def test_wrong_company_name_is_detected(state):
    _, package = await package_for(state, [
        sourced_fact("company_name", "Fictional Oven", "Welcome to Fictional Oven."),
        sourced_fact("number_of_branches", 4, "We operate four locations across Testland."),
    ])

    result = validate_email_claims(
        "a quick question", "Other Bakery has 4 locations.",
        package, company_name="Fictional Oven",
    )

    assert result["claims"][0]["validation_result"] == "contradicted"


@pytest.mark.asyncio
async def test_expired_price_cannot_be_used_as_current(state):
    old = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    _, package = await package_for(state, [
        sourced_fact(
            "pricing", "$80 per month", "The service costs $80 per month.",
            observed_at=old, verified_at=old,
        ),
    ])

    assert package["expired_information"]
    result = validate_email_claims(
        "pricing", "The current price is $80 per month.", package,
    )

    assert result["safe_for_automatic_send"] is False
    assert result["claims"][0]["validation_result"] == "expired"


@pytest.mark.asyncio
async def test_conflicting_sources_are_disputed_not_silently_resolved(state):
    _, package = await package_for(state, [
        sourced_fact("number_of_branches", 4, "We operate four locations."),
        sourced_fact(
            "number_of_branches", 5, "Our five locations serve the region.",
            source_url="https://directory.example/fictional-oven",
            source_reliability="reputable_secondary",
        ),
    ])

    assert {fact["verification_status"] for fact in package["contradicted_information"]} == {
        "disputed"
    }
    result = validate_email_claims(
        "locations", "Fictional Oven has 4 locations.",
        package, company_name="Fictional Oven",
    )
    assert result["claims"][0]["validation_result"] == "contradicted"


def test_inference_is_separated_and_only_qualified_wording_passes():
    observed = datetime.now(UTC).isoformat()
    package = build_evidence_package(
        [{
            "id": "inference-1", "company_id": "company-1", "version": 1,
            "fact_key": "number_of_branches", "value_json": "4",
            "classification": "estimate", "source_url": "https://fictional.example/about",
            "source_domain": "fictional.example", "source_excerpt": "Four locations",
            "observed_at": observed, "verified_at": observed, "confidence": 0.99,
            "source_reliability": "official_primary", "extraction_method": "estimate",
            "is_explicit": 0,
        }],
        company_id="company-1", company_domain="fictional.example",
        current_version=1,
    )

    assert not package["verified_facts"]
    assert package["inferences"][0]["verification_status"] == "inference"
    result = validate_email_claims(
        "a thought", "You might have 4 locations.",
        package, company_name="Fictional Oven",
    )
    assert result["decision"] == "qualified"
    assert result["claims"][0]["validation_result"] == "qualified"


@pytest.mark.asyncio
async def test_search_snippet_alone_never_becomes_verified(state):
    _, package = await package_for(state, [
        sourced_fact(
            "services", "roof repair", "The business offers roof repair.",
            extraction_method="search_snippet",
        ),
    ])

    assert package["verified_facts"] == []
    assert package["unverified_information"][0]["source_reliability"] == "weak_unverified"


@pytest.mark.asyncio
async def test_email_review_is_append_only_and_keeps_evidence_references(state):
    company_id, package = await package_for(state, [
        sourced_fact("number_of_branches", 4, "We operate four locations."),
    ])
    prospect_id = await state.add_prospect(Prospect(
        first_name="Casey", last_name="Example", company="Fictional Oven",
        email="casey@fictional.example", company_id=company_id,
        email_status="verified",
    ))
    outbox_id = await state.add_outbox_item(
        prospect_id=prospect_id, to_email="casey@fictional.example",
        subject="locations", body="Fictional Oven has 4 locations.",
        send_at=datetime.now(UTC).isoformat(), status="pending_review",
    )
    validation = validate_email_claims(
        "locations", "Fictional Oven has 4 locations.",
        package, company_name="Fictional Oven",
    )

    await state.record_email_claim_review(
        outbox_id=outbox_id, prospect_id=prospect_id, company_id=company_id,
        subject="locations", body="Fictional Oven has 4 locations.",
        validation=validation, final_decision="draft_ready",
    )
    stored = await state.get_email_claim_review(outbox_id)
    assert stored["generated_content"]["body"] == "Fictional Oven has 4 locations."
    assert stored["research_version"] == package["research_version"]
    assert stored["claims"][0]["supporting_evidence_ids"]
    assert stored["claims"][0]["supporting_evidence"][0]["source_excerpt"]


@pytest.mark.asyncio
async def test_research_refresh_revalidates_approved_drafts(state):
    company_id, _ = await package_for(state, [
        sourced_fact("number_of_branches", 4, "We operate four locations."),
    ])
    prospect_id = await state.add_prospect(Prospect(
        first_name="Casey", last_name="Example", company="Fictional Oven",
        email="casey@fictional.example", company_id=company_id,
        email_status="verified",
    ))
    outbox_id = await state.add_outbox_item(
        prospect_id=prospect_id, to_email="casey@fictional.example",
        subject="locations", body="Fictional Oven has 4 locations.",
        send_at=datetime.now(UTC).isoformat(), status="approved",
        approved_by="autopilot",
    )
    before = await state.validate_outbox_claims(
        outbox_id, final_decision="draft_ready",
    )
    assert before["safe_for_automatic_send"] is True

    await state.record_company_profile(
        company_id, {"name": "Fictional Oven", "revision": 2},
        [sourced_fact("number_of_branches", 5, "We operate five locations.")],
        source="official_website", source_url="https://fictional.example/about",
    )

    refreshed = await state.get_email_claim_review(outbox_id)
    assert refreshed["research_version"] == 2
    assert refreshed["final_decision"] == "research_refresh_requires_review"
    assert (await state.get_outbox_item(outbox_id))["status"] == "pending_review"


@pytest.mark.asyncio
async def test_adversarial_plausible_statistic_and_false_personal_review_are_blocked(state):
    _, package = await package_for(state, [
        sourced_fact("company_name", "Fictional Oven", "Welcome to Fictional Oven."),
    ])

    statistic = validate_email_claims(
        "a quick thought", "You lose 20 customers every month.",
        package, company_name="Fictional Oven",
    )
    personal_claim = validate_email_claims(
        "a quick thought", "I reviewed your website yesterday.",
        package, company_name="Fictional Oven",
    )

    assert statistic["safe_for_automatic_send"] is False
    assert statistic["claims"][0]["validation_result"] == "unsupported"
    assert personal_claim["safe_for_automatic_send"] is False
    assert personal_claim["claims"][0]["validation_result"] == "requires_review"
