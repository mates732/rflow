import sqlite3
import uuid

import pytest

from sellbird.legacy_import import LegacyImportConflict, LegacyImportError
from sellbird.models.company import Company
from sellbird.models.prospect import Prospect
from sellbird.state import StateManager

NAMESPACE = uuid.UUID("0af5f70e-7670-4b9d-9e02-58171761f4e3")


def _id(kind, index):
    return str(uuid.uuid5(NAMESPACE, f"{kind}-{index}"))


def synthetic_legacy_rows():
    leads = [
        {"id": _id("lead", i), "email": f"lead{i}@example.test", "status": "ready"}
        for i in range(87)
    ]
    outreach = [
        {
            "id": _id("outreach", i), "email": f"past{i}@example.org",
            "company_domain": f"business{i}.example.org", "contact_count": i + 1,
        }
        for i in range(330)
    ]
    messages = []
    for i in range(130):
        status = "sent" if i < 16 else "draft"
        messages.append({
            "id": _id("message", i), "to_email": f"message{i}@example.net",
            "status": status,
            "sent_at": "2026-01-02T03:04:05Z" if 16 <= i < 46 or i < 16 else "",
            "provider_message_id": "",
        })
    return leads, outreach, messages


@pytest.mark.asyncio
async def test_import_preserves_legacy_counts_payloads_and_ambiguous_drafts(tmp_path):
    state = StateManager(str(tmp_path / "import.db"))
    await state.init_db()
    leads, outreach, messages = synthetic_legacy_rows()

    result = await state.import_legacy_history(
        leads=leads, historical_outreach=outreach, outreach_messages=messages,
    )
    assert result["counts"] == {
        "leads": 87, "historical_outreach": 330, "outreach_messages": 130,
    }
    assert result["reconciliation_count"] == 30
    async with state._connect() as db:
        counts = await (await db.execute(
            """SELECT
                 (SELECT count(*) FROM legacy_lead_imports),
                 (SELECT count(*) FROM legacy_outreach_events),
                 (SELECT count(*) FROM legacy_messages),
                 (SELECT count(*) FROM reconciliation_queue),
                 (SELECT count(*) FROM suppressions),
                 (SELECT count(*) FROM outreach_authorizations),
                 (SELECT count(*) FROM outbox)"""
        )).fetchone()
        lead = await (await db.execute(
            """SELECT source_id,source_email,source_status,source_payload
               FROM legacy_lead_imports WHERE source_id=?""",
            (leads[0]["id"],),
        )).fetchone()
        unresolved = await (await db.execute(
            """SELECT source_status FROM legacy_messages
               WHERE source_id=?""",
            (messages[20]["id"],),
        )).fetchone()

    assert tuple(counts) == (87, 330, 130, 30, 0, 0, 0)
    assert lead[0:3] == (leads[0]["id"], leads[0]["email"], "ready")
    assert '"status":"ready"' in lead[3]
    assert unresolved[0] == "draft"


@pytest.mark.asyncio
async def test_import_is_idempotent_and_payload_conflicts_roll_back(tmp_path):
    state = StateManager(str(tmp_path / "import-repeat.db"))
    await state.init_db()
    rows = synthetic_legacy_rows()
    await state.import_legacy_history(
        leads=rows[0], historical_outreach=rows[1], outreach_messages=rows[2],
    )
    await state.import_legacy_history(
        leads=rows[0], historical_outreach=rows[1], outreach_messages=rows[2],
    )

    changed = [dict(row) for row in rows[0]]
    changed[0]["status"] = "contacted"
    with pytest.raises(LegacyImportConflict):
        await state.import_legacy_history(
            leads=changed,
            historical_outreach=rows[1],
            outreach_messages=rows[2],
        )

    async with state._connect() as db:
        imported = await (await db.execute(
            "SELECT source_status FROM legacy_lead_imports WHERE source_id=?",
            (rows[0][0]["id"],),
        )).fetchone()
        run_count = await (await db.execute(
            "SELECT count(*) FROM legacy_import_runs"
        )).fetchone()
        queue_count = await (await db.execute(
            "SELECT count(*) FROM reconciliation_queue"
        )).fetchone()
    assert imported[0] == "ready"
    assert run_count[0] == 2
    assert queue_count[0] == 30


@pytest.mark.asyncio
async def test_import_rejects_wrong_counts_and_non_uuid_source_id(tmp_path):
    state = StateManager(str(tmp_path / "import-invalid.db"))
    await state.init_db()
    rows = synthetic_legacy_rows()
    expected = {"leads": 86, "historical_outreach": 330, "outreach_messages": 130}
    with pytest.raises(LegacyImportError, match="count mismatch"):
        await state.import_legacy_history(
            leads=rows[0], historical_outreach=rows[1],
            outreach_messages=rows[2], expected_counts=expected,
        )
    invalid = [dict(row) for row in rows[0]]
    invalid[0]["id"] = "not-a-uuid"
    with pytest.raises(LegacyImportError, match="UUID"):
        await state.import_legacy_history(
            leads=invalid, historical_outreach=rows[1],
            outreach_messages=rows[2],
        )


@pytest.mark.asyncio
async def test_company_profile_versions_are_append_only_and_context_fails_closed(tmp_path):
    state = StateManager(str(tmp_path / "profile.db"))
    await state.init_db()
    company_id = await state.add_company(
        Company(name="Fictional Example", domain="example.test")
    )
    fact = {
        "fact_key": "description", "value": "Fictional service company",
        "classification": "verified", "source_url": "https://example.test/about",
        "observed_at": "2026-11-18T10:00:00Z",
        "verified_at": "2026-11-18T10:00:00Z", "confidence": 1.0,
    }

    first = await state.record_company_profile(
        company_id, {"name": "Fictional Example"}, [fact],
        source="website", source_url="https://example.test/about",
    )
    second = await state.record_company_profile(
        company_id, {"name": "Fictional Example", "summary": "Updated"},
        [fact], source="website", source_url="https://example.test/about",
    )
    assert (first, second) == (1, 2)

    async with state._connect() as db:
        versions = await (await db.execute(
            "SELECT count(*) FROM company_profile_versions WHERE company_id=?",
            (company_id,),
        )).fetchone()
        facts = await (await db.execute(
            "SELECT count(*) FROM company_profile_facts WHERE company_id=?",
            (company_id,),
        )).fetchone()
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            await db.execute(
                "DELETE FROM company_profile_versions WHERE company_id=?",
                (company_id,),
            )
    assert versions[0] == 2
    assert facts[0] == 2
    context = await state.get_outreach_context_for_draft("missing-prospect")
    assert context["eligible"] is False
    assert "prospect_missing" in context["blockers"]


@pytest.mark.asyncio
async def test_verified_profile_fact_requires_source_and_verification_time(tmp_path):
    state = StateManager(str(tmp_path / "verified-profile.db"))
    await state.init_db()
    company_id = await state.add_company(
        Company(name="Fictional Example", domain="example.test")
    )
    with pytest.raises(ValueError, match="source and verification time"):
        await state.record_company_profile(
            company_id, {"name": "Fictional Example"},
            [{
                "fact_key": "description", "value": "Fictional description",
                "classification": "verified",
                "source_url": "https://example.test/about",
            }],
            source="website",
        )


@pytest.mark.asyncio
async def test_prospects_create_normalized_contacts_and_shared_mailboxes_stay_unverified(tmp_path):
    state = StateManager(str(tmp_path / "normalized-contacts.db"))
    await state.init_db()
    company = Company(name="Fictional Example", domain="example.test")
    company_id = await state.add_company(company)
    person = Prospect(
        company_id=company_id, first_name="Casey", last_name="Example",
        email="casey@example.test", email_verified=True, email_status="verified",
        title="Operations Lead", source_url="https://example.test/team",
    )
    person_id = await state.add_prospect(person)
    saved_person = await state.get_prospect(person_id)
    assert saved_person and saved_person.contact_id
    async with state._connect() as db:
        person_rows = await (await db.execute(
            """SELECT c.contact_type,c.identity_status,a.verification_status,
                      a.is_shared,cc.relationship_status
               FROM prospects p JOIN contacts c ON c.id=p.contact_id
               JOIN contact_addresses a ON a.contact_id=c.id
               JOIN company_contacts cc ON cc.contact_id=c.id
               WHERE p.id=?""",
            (person_id,),
        )).fetchone()
    assert tuple(person_rows) == (
        "person", "unresolved", "verified", 0, "unverified",
    )
    await state.verify_outreach_recipient_identity(
        person_id, company_source="https://example.test/about",
        contact_source="https://example.test/team",
    )
    async with state._connect() as db:
        verified = await (await db.execute(
            """SELECT c.identity_status,ca.verification_status,cc.relationship_status,
                      COUNT(a.id)
               FROM prospects p JOIN companies co ON co.id=p.company_id
               JOIN contacts c ON c.id=p.contact_id
               JOIN contact_addresses ca ON ca.contact_id=c.id
               JOIN company_contacts cc ON cc.contact_id=c.id
               LEFT JOIN audit_log a ON a.entity_id=p.id
                 AND a.action='recipient_identity_verified'
               WHERE p.id=? GROUP BY c.identity_status,ca.verification_status,
                 cc.relationship_status""",
            (person_id,),
        )).fetchone()
    assert tuple(verified) == ("verified", "verified", "verified", 1)

    shared = Prospect(
        company_id=company_id, email="team@example.test", title="Company inbox",
        source="company_inbox", source_url="https://example.test/contact",
    )
    shared_id = await state.add_prospect(shared)
    async with state._connect() as db:
        shared_rows = await (await db.execute(
            """SELECT c.contact_type,c.identity_status,a.is_shared
               FROM prospects p JOIN contacts c ON c.id=p.contact_id
               JOIN contact_addresses a ON a.contact_id=c.id WHERE p.id=?""",
            (shared_id,),
        )).fetchone()
    assert tuple(shared_rows) == ("shared_mailbox", "unresolved", 1)
    with pytest.raises(ValueError, match="shared or unresolved"):
        await state.verify_outreach_recipient_identity(
            shared_id, company_source="https://example.test/about",
            contact_source="https://example.test/contact",
        )
