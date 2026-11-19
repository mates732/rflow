
import pytest

from sellbird.knowledge_ingest import (
    SOURCE_OF_TRUTH_SOURCE,
    STAGEABLE_SOURCE,
    current_approved_knowledge,
    load_current_approved_knowledge,
    preview_knowledge_sources,
    relevant_approved_knowledge,
    source_of_truth_context,
    stage_knowledge_candidates,
)
from sellbird.state import StateManager
from tests.test_dashboard_signals import client  # noqa: F401


def write_source(root, content):
    source = root / "skills" / "communication_knowledge.local.md"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(content, encoding="utf-8")
    return source


def write_source_of_truth(root, content):
    source = root / SOURCE_OF_TRUTH_SOURCE
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(content, encoding="utf-8")
    return source


@pytest.mark.asyncio
async def test_source_of_truth_stages_pending_and_requires_item_review(tmp_path):
    root = tmp_path / "workspace"
    text = (
        "---\napproval_status: pending_human_review\nverification_status: unverified\n---\n"
        "# R FLOW\n\n"
        "## 3. Obchodní nabídka a pravidla\n\n"
        "### Fictional service — produkt nabízený zákazníkům\n\n"
        "The fictional service offers individually designed virtual assistants.\n\n"
        "The current codebase does not prove a deployed phone runtime.\n\n"
        "### Produkt a přizpůsobení\n\n"
        "The fictional assistant can handle a sample question, subject to review.\n\n"
        "### Dvě možné formy spolupráce\n\n"
        "A fictional credit model is a candidate and has no approved rates.\n\n"
        "### Interní poznámka\n\n"
        "This unrelated internal paragraph must not enter customer prompts.\n"
    )
    write_source_of_truth(root, text)
    state = StateManager(str(tmp_path / "state.db"))
    await state.init_db()

    preview = preview_knowledge_sources(root)
    candidates = [
        item for item in preview["candidates"]
        if item["source_path"] == SOURCE_OF_TRUTH_SOURCE
    ]
    assert len(candidates) == 3
    assert all(item["status"] == "CANDIDATE" for item in candidates)
    assert all(item["auto_reply_allowed"] is False for item in candidates)
    assert all(item["verification_status"] == "unverified" for item in candidates)
    assert all(item["source_ref"].startswith(SOURCE_OF_TRUTH_SOURCE) for item in candidates)
    assert all("Internal paragraph" not in item["content"] for item in candidates)
    assert all("current codebase" not in item["content"] for item in candidates)
    coverage = preview["source_of_truth_category_coverage"]
    assert coverage["products_services"]["status"] == "CANDIDATE"
    assert coverage["assistant_capabilities"]["status"] == "CANDIDATE"
    assert coverage["pricing"]["status"] == "CANDIDATE"
    assert coverage["company_overview"]["status"] == "UNKNOWN"
    assert coverage["target_customers"]["status"] == "UNKNOWN"

    await stage_knowledge_candidates(
        state, [candidates[0]["candidate_id"]], root,
    )
    [entry] = await state.list_knowledge_entries()
    assert entry["approved"] == 0
    assert entry["review_status"] == "pending"
    assert entry["verification_status"] == "unverified"
    assert entry["source_path"] == SOURCE_OF_TRUTH_SOURCE
    assert entry["source_sha256"] == candidates[0]["source_sha256"]
    entries = await load_current_approved_knowledge(state, root)
    assert entries == []
    relevant = relevant_approved_knowledge(
        "What can this fictional virtual assistant do?", entries,
    )
    assert relevant == []

    assert await state.review_knowledge_entry(
        entry["id"], "approved", verification_status="operator_verified",
    )
    entries = await load_current_approved_knowledge(state, root)
    assert len(entries) == 1
    assert "individually designed virtual assistants" in source_of_truth_context(entries)

@pytest.mark.asyncio
async def test_source_of_truth_changes_fail_closed_without_approving_other_entries(
    tmp_path,
):
    root = tmp_path / "workspace"
    source = write_source_of_truth(
        root,
        "# R FLOW\n\n## 3. Obchodní nabídka a pravidla\n\n"
        "### Fictional service — produkt nabízený zákazníkům\n\n"
        "The fictional service is a virtual assistant.\n",
    )
    state = StateManager(str(tmp_path / "state.db"))
    await state.init_db()
    entry_id = await state.save_knowledge_entry(
        "", "Reviewed detail", "general_information",
        "A fictional, operator-reviewed detail.", source_ref="Operator test fixture",
    )
    assert await state.review_knowledge_entry(
        entry_id, "approved", verification_status="operator_verified",
    )

    preview = preview_knowledge_sources(root)
    candidate = next(
        item for item in preview["candidates"]
        if item["source_path"] == SOURCE_OF_TRUTH_SOURCE
    )
    await stage_knowledge_candidates(state, [candidate["candidate_id"]], root)
    [staged] = [
        item for item in await state.list_knowledge_entries()
        if item["source_path"] == SOURCE_OF_TRUTH_SOURCE
    ]
    assert await state.review_knowledge_entry(
        staged["id"], "approved", verification_status="operator_verified",
    )

    write_source_of_truth(root, source.read_text(encoding="utf-8") + "\nChanged after approval.\n")
    entries = await load_current_approved_knowledge(state, root)
    assert [entry["id"] for entry in entries] == [entry_id]


@pytest.mark.asyncio
async def test_staging_is_idempotent_unverified_and_invalidated_by_source_change(tmp_path):
    root = tmp_path / "workspace"
    write_source(root, "# Service\n\nThe fictional service supports basic scheduling.\n")
    state = StateManager(str(tmp_path / "state.db"))
    await state.init_db()

    preview = preview_knowledge_sources(root)
    candidate = next(item for item in preview["candidates"] if item["stageable"])
    result = await stage_knowledge_candidates(state, [candidate["candidate_id"]], root)
    assert result == {"staged": 1, "already_present": 0}

    entry = (await state.list_knowledge_entries())[0]
    assert entry["approved"] == 0
    assert entry["review_status"] == "pending"
    assert entry["verification_status"] == "unverified"
    assert entry["source_ref"] == candidate["source_ref"]
    assert current_approved_knowledge([entry], root) == []

    repeated = await stage_knowledge_candidates(
        state, [candidate["candidate_id"]], root,
    )
    assert repeated == {"staged": 0, "already_present": 1}

    assert await state.review_knowledge_entry(
        entry["id"], "approved", verification_status="operator_verified",
    )
    approved = await state.list_knowledge_entries(approved_only=True)
    assert len(current_approved_knowledge(approved, root)) == 1

    write_source(root, "# Service\n\nThe fictional service supports appointment reminders.\n")
    assert current_approved_knowledge(approved, root) == []


@pytest.mark.asyncio
async def test_contact_bearing_candidate_is_not_exposed_or_stageable(tmp_path):
    root = tmp_path / "workspace"
    write_source(
        root,
        "# Contact details\n\nContact the fictional team at help@example.test.\n",
    )
    state = StateManager(str(tmp_path / "state.db"))
    await state.init_db()

    candidate = preview_knowledge_sources(root)["candidates"][0]
    assert not candidate["stageable"]
    assert candidate["content"] == ""
    with pytest.raises(ValueError, match="unavailable for staging"):
        await stage_knowledge_candidates(state, [candidate["candidate_id"]], root)
    assert await state.list_knowledge_entries() == []


@pytest.mark.asyncio
async def test_rejected_entries_remain_unapproved(tmp_path):
    root = tmp_path / "workspace"
    write_source(root, "# Service\n\nThe fictional service supports scheduling.\n")
    state = StateManager(str(tmp_path / "state.db"))
    await state.init_db()

    candidate = preview_knowledge_sources(root)["candidates"][0]
    await stage_knowledge_candidates(state, [candidate["candidate_id"]], root)
    entry = (await state.list_knowledge_entries())[0]
    assert await state.review_knowledge_entry(entry["id"], "rejected")

    rejected = (await state.list_knowledge_entries())[0]
    assert rejected["approved"] == 0
    assert rejected["review_status"] == "rejected"
    assert current_approved_knowledge([rejected], root) == []


@pytest.mark.asyncio
async def test_manual_knowledge_save_cannot_bypass_explicit_review(tmp_path):
    state = StateManager(str(tmp_path / "state.db"))
    await state.init_db()

    with pytest.raises(TypeError):
        await state.save_knowledge_entry(
            "", "Service fact", "general_information", "A fictional fact.",
            approved=True, source_ref="Operator-reviewed test fixture",
            verification_status="operator_verified",
        )
    assert await state.list_knowledge_entries() == []

    entry_id = await state.save_knowledge_entry(
        "", "Service fact", "general_information", "A fictional fact.",
        source_ref="Operator-reviewed test fixture",
    )
    [entry] = await state.list_knowledge_entries()
    assert entry["id"] == entry_id
    assert entry["approved"] == 0
    assert entry["review_status"] == "pending"
    assert entry["verification_status"] == "unverified"


def test_only_original_local_skill_is_importable_and_stays_pending(
    client, tmp_path, monkeypatch,
):
    from sellbird import workspace_home
    from sellbird.workspace_home import Home

    root = tmp_path / "workspace"
    write_source(
        root,
        "# Services\n\nThe fictional service supports scheduling.\n",
    )
    product_skill = root / "skills" / "product_knowledge.md"
    product_skill.write_text("Fictional product context.\n", encoding="utf-8")
    monkeypatch.setattr(workspace_home, "current_home", lambda: Home.for_root(root))

    preview = client.get("/api/knowledge/import-preview")
    assert preview.status_code == 200
    candidates = preview.json()["candidates"]
    assert candidates
    assert {item["source_path"] for item in candidates} == {STAGEABLE_SOURCE}
    assert all(item["stageable"] for item in candidates)
    assert all(item["verification_status"] == "unverified" for item in candidates)
    assert all("approval_status" not in item["content"] for item in candidates)
    assert not any(
        item["path"].startswith("docs/knowledge_candidates/")
        for item in preview.json()["sources"]
    )
    audits = {item["path"]: item for item in preview.json()["sources"]}
    assert audits[STAGEABLE_SOURCE]["present"]
    assert audits[STAGEABLE_SOURCE]["candidate_count"] == len(candidates)
    assert audits["skills/product_knowledge.md"]["present"]
    assert audits["skills/product_knowledge.md"]["candidate_count"] == 0

    candidate_ids = [item["candidate_id"] for item in candidates]
    staged = client.post("/api/knowledge/import", json={"candidate_ids": candidate_ids})
    assert staged.status_code == 200
    assert staged.json() == {
        "success": True, "staged": len(candidate_ids), "already_present": 0,
    }
    repeated = client.post("/api/knowledge/import", json={"candidate_ids": candidate_ids})
    assert repeated.json() == {
        "success": True, "staged": 0, "already_present": len(candidate_ids),
    }

    entries = client.get("/api/knowledge").json()["entries"]
    assert len(entries) == len(candidate_ids)
    assert {item["source_path"] for item in entries} == {STAGEABLE_SOURCE}
    assert all(
        item["approved"] == 0
        and item["review_status"] == "pending"
        and item["verification_status"] == "unverified"
        and item["source_current"] is True
        for item in entries
    )
    assert current_approved_knowledge(entries, root) == []
