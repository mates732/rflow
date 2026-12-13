import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rflow.knowledge_ingest import (
    SOURCE_OF_TRUTH_SOURCE,
    current_approved_knowledge,
    preview_knowledge_sources,
)
from rflow.knowledge_review_sandbox import (
    MARKER_TEXT,
    ReviewSandbox,
    SandboxSafetyError,
    create_app,
    render_review_txt,
)
from rflow.database_config import validate_sqlite_path
from rflow.paths import PROJECT_ROOT
from rflow.state import MIGRATIONS


def _workspace(tmp_path: Path) -> tuple[Path, Path, list[dict]]:
    root = tmp_path / "workspace"
    source = root / SOURCE_OF_TRUTH_SOURCE
    source.parent.mkdir(parents=True)
    candidates_text = "\n\n".join(
        f"### Fictional candidate {index} — produkt nabízený zákazníkům\n\n"
        f"Fictional candidate statement {index} describes a made-up workflow."
        for index in range(14)
    )
    source.write_text(
        "# R FLOW\n\n## 3. Obchodní nabídka a pravidla\n\n"
        + candidates_text + "\n",
        encoding="utf-8",
    )
    candidates = [
        item for item in preview_knowledge_sources(root)["candidates"]
        if item["source_path"] == SOURCE_OF_TRUTH_SOURCE and item["stageable"]
    ]
    assert len(candidates) == 14
    return root, source, candidates


def _seed(path: Path, candidates: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    selected = candidates[0]
    path.write_text(json.dumps({
        "owner_confirmation": {
            "date": "2026-11-18",
            "text": "The fictional owner confirmed two made-up options.",
        },
        "preparation_flags": {
            candidates[1]["candidate_id"]: "needs_revision",
        },
        "overrides": {
            selected["candidate_id"]: {
                "title": "Fictional revised candidate",
                "category": "cooperation_process",
                "content": "A fictional candidate prepared for review.",
                "owner_confirmation": True,
                "source_ref_note": "Synthetic test provenance.",
            },
        },
    }), encoding="utf-8")


def _sandbox(tmp_path: Path, root: Path, candidates: list[dict]) -> ReviewSandbox:
    directory = tmp_path / "isolated"
    seed = directory / "review_seed.json"
    _seed(seed, candidates)
    return ReviewSandbox(
        source_root=root,
        directory=directory,
        seed_path=seed,
        marker_path=directory / "ISOLATED-TEST-DATABASE",
        token_path=directory / "dashboard-token",
        production_db=tmp_path / "production.sqlite3",
    )


def _client(sandbox: ReviewSandbox):
    return TestClient(create_app(sandbox), base_url="http://127.0.0.1:5567")


def test_default_sandbox_construction_does_not_require_global_test_root(monkeypatch):
    monkeypatch.delenv("RFLOW_TEST_ROOT", raising=False)
    sandbox = ReviewSandbox()
    assert Path(sandbox.state.db_path).is_relative_to(sandbox.directory.resolve())


def test_test_root_cannot_contain_the_production_database(tmp_path):
    with pytest.raises(ValueError, match="inside RFLOW_TEST_ROOT"):
        validate_sqlite_path(
            str(tmp_path / "candidate.sqlite3"),
            test_mode=True,
            test_root=PROJECT_ROOT / "data",
        )


def test_sandbox_initializes_v30_and_seeds_fourteen_pending_candidates(tmp_path):
    root, _source, candidates = _workspace(tmp_path)
    sandbox = _sandbox(tmp_path, root, candidates)
    with _client(sandbox) as client:
        token = sandbox.token_store.get()
        response = client.get("/api/review-data", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    payload = response.json()
    assert payload["label"] == "TEST / ISOLATED"
    assert payload["email_enabled"] is payload["ai_enabled"] is payload["automation_enabled"] is False
    assert len(payload["entries"]) == 14
    assert all(
        not entry["approved"]
        and entry["review_status"] == "pending"
        and entry["verification_status"] == "unverified"
        for entry in payload["entries"]
    )
    assert [entry for entry in payload["entries"] if entry["review_details"]["preparation_status"] == "needs_revision"]
    reviewed = next(entry for entry in payload["entries"] if entry["title"] == "Fictional revised candidate")
    assert reviewed["review_details"]["original_content"] == candidates[0]["content"]
    assert reviewed["review_details"]["recommended_content"] == "A fictional candidate prepared for review."
    assert "2026-11-18" in reviewed["source_ref"]
    assert reviewed["review_details"]["owner_confirmation_text"] == (
        "The fictional owner confirmed two made-up options."
    )
    assert reviewed["source_sha256"] == candidates[0]["source_sha256"]
    assert reviewed["content_sha256"] == hashlib.sha256(
        b"A fictional candidate prepared for review."
    ).hexdigest()

    with sqlite3.connect(sandbox.db_path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("SELECT COUNT(*) FROM knowledge_review_history").fetchone()[0] == 1
        history = db.execute(
            "SELECT decision,reviewed_by,content FROM knowledge_review_history"
        ).fetchone()
        assert history == ("edited", "isolated sandbox preparation", candidates[0]["content"])
        assert db.execute("SELECT COUNT(*) FROM review_sandbox_details").fetchone()[0] == 14
    assert sandbox.marker_path.read_text(encoding="ascii") == MARKER_TEXT
    assert sandbox.db_path != sandbox.production_db


def test_review_text_renderer_keeps_complete_original_and_recommended_content(tmp_path):
    root, _source, candidates = _workspace(tmp_path)
    sandbox = _sandbox(tmp_path, root, candidates)
    with _client(sandbox) as client:
        token = sandbox.token_store.get()
        entries = client.get(
            "/api/review-data",
            headers={"Authorization": f"Bearer {token}"},
        ).json()["entries"]
    rendered = render_review_txt(entries)
    assert rendered.count("POLOŽKA ") == 14
    assert rendered.count("[ ] OK – schvaluji toto přesné znění") == 14
    assert rendered.count("[ ] NE – neschvaluji, požaduji úpravu") == 14
    assert "Fictional candidate statement 0 describes a made-up workflow." in rendered
    assert "A fictional candidate prepared for review." in rendered
    assert candidates[0]["candidate_id"] in rendered
    assert "PŮVODNÍ ÚPLNÉ ZNĚNÍ:" in rendered
    assert "NAVRHOVANÉ ÚPLNÉ ZNĚNÍ:" in rendered


def test_review_decisions_are_individual_authenticated_and_audited(tmp_path):
    root, _source, candidates = _workspace(tmp_path)
    sandbox = _sandbox(tmp_path, root, candidates)
    with _client(sandbox) as client:
        token = sandbox.token_store.get()
        headers = {"Authorization": f"Bearer {token}"}
        entries = client.get("/api/review-data", headers=headers).json()["entries"]
        actions = [
            ("approve", True, "approved", "verified reviewer"),
            ("reject", False, "rejected", "verified reviewer"),
            ("needs_revision", False, "needs_revision", "verified reviewer"),
            ("keep_pending", False, "pending", "verified reviewer"),
        ]
        for entry, (action, confirmed, expected, reviewer) in zip(entries[:4], actions):
            response = client.post(
                f"/api/review/{entry['id']}",
                headers=headers,
                json={
                    "decision": action,
                    "reviewed_by": reviewer,
                    "verified": confirmed,
                    "note": f"Review note for {action}.",
                },
            )
            assert response.status_code == 200
            updated = client.get("/api/review-data", headers=headers).json()["entries"]
            revised = next(item for item in updated if item["id"] == entry["id"])
            assert revised["review_status"] == expected

        assert client.get("/api/review-data").status_code == 401
        invalid_approval = client.post(
            f"/api/review/{entries[4]['id']}",
            headers=headers,
            json={
                "decision": "approve",
                "reviewed_by": "verified reviewer",
                "verified": False,
                "note": "",
            },
        )
        assert invalid_approval.status_code == 400

    with sqlite3.connect(sandbox.db_path) as db:
        history = db.execute(
            "SELECT decision,reviewed_by,note FROM knowledge_review_history ORDER BY reviewed_at,id"
        ).fetchall()
    assert [row[0] for row in history] == [
        "edited", "approved", "rejected", "needs_revision", "pending",
    ]
    assert all(row[1] == "verified reviewer" for row in history[1:])


def test_consolidated_knowledge_loads_as_eleven_approved_and_locks_review(tmp_path):
    import asyncio

    root, source, candidates = _workspace(tmp_path)
    sandbox = _sandbox(tmp_path, root, candidates)
    groups = [
        [0], [1], [2], [3], [4], [5], [6, 7], [8, 9], [10, 11], [12], [13],
    ]

    async def create_consolidation():
        await sandbox.initialize()
        source_entries = {
            entry["id"]: entry for entry in await sandbox.state.list_knowledge_entries()
        }
        source_digest = hashlib.sha256(source.read_bytes()).hexdigest()
        batch_id = "synthetic-consolidation"
        with sqlite3.connect(sandbox.db_path) as db:
            db.execute(
                """INSERT INTO knowledge_consolidation_batches
                   (batch_id,owner,approved_at,decision_source,source_document_sha256,
                    source_candidate_count,consolidated_count,note)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (
                    batch_id, "Test Reviewer", "2026-11-18T12:00:00+01:00",
                    "Explicit synthetic owner confirmation.", source_digest, 14, 11,
                    "Synthetic consolidation test.",
                ),
            )
        for number, indices in enumerate(groups, start=1):
            entry_id = f"consolidated-test-{number:02}"
            linked = [candidates[index] for index in indices]
            old_ids = ["source-" + item["candidate_id"] for item in linked]
            original_text = "\n\n".join(
                f"[{old_id}]\n{source_entries[old_id]['content']}" for old_id in old_ids
            )
            source_refs = list(dict.fromkeys(
                source_entries[old_id]["source_ref"] for old_id in old_ids
            ))
            source_sections = list(dict.fromkeys(
                source_entries[old_id]["source_section"] for old_id in old_ids
            ))
            content = f"Synthetic consolidated knowledge item {number}."
            source_ref = "; ".join(source_refs + [f"merged candidate IDs: {', '.join(old_ids)}"])
            await sandbox.state.save_knowledge_entry(
                entry_id, f"Synthetic consolidated item {number}", "general_information",
                content, source_ref=source_ref, source_path=SOURCE_OF_TRUTH_SOURCE,
                source_section="; ".join(source_sections), source_sha256=source_digest,
                ingested_at="2026-11-18T12:00:00+01:00",
            )
            with sqlite3.connect(sandbox.db_path) as db:
                db.execute(
                    """INSERT INTO review_sandbox_details
                       (entry_id,candidate_id,original_content,recommended_content,
                        preparation_status,source_ref_note,original_content_sha256,created_at)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (
                        entry_id, entry_id, original_text, content, "ready_for_review",
                        json.dumps({
                            "candidate_order": min(indices) + 1,
                            "provenance_note": "Synthetic test provenance.",
                            "unresolved_questions": [],
                            "merged_candidate_ids": old_ids,
                            "merge_note": "Synthetic duplicate merge.",
                        }),
                        hashlib.sha256(original_text.encode()).hexdigest(),
                        "2026-11-18T12:00:00+01:00",
                    ),
                )
                db.executemany(
                    """INSERT INTO knowledge_consolidation_links
                       (batch_id,final_entry_id,source_entry_id,source_candidate_id,
                        source_order,source_content_sha256,merge_note)
                       VALUES (?,?,?,?,?,?,?)""",
                    [
                        (
                            batch_id, entry_id, old_id, item["candidate_id"],
                            indices[0] + 1,
                            hashlib.sha256(source_entries[old_id]["content"].encode()).hexdigest(),
                            "Synthetic duplicate merge.",
                        )
                        for item, old_id in zip(linked, old_ids)
                    ],
                )
            assert await sandbox.state.review_knowledge_entry(
                entry_id, "approved", verification_status="operator_verified",
                reviewed_by="Test Reviewer", note="Explicit synthetic owner approval.",
                source_root=root,
            )
        with sqlite3.connect(sandbox.db_path) as db:
            db.execute(
                "INSERT OR REPLACE INTO review_sandbox_state(key,value) "
                "VALUES ('consolidation_complete','yes')"
            )

    asyncio.run(create_consolidation())
    consolidated = ReviewSandbox(
        source_root=root,
        directory=sandbox.directory,
        seed_path=sandbox.seed_path,
        marker_path=sandbox.marker_path,
        token_path=sandbox.token_store.path,
        production_db=sandbox.production_db,
    )
    with _client(consolidated) as client:
        token = consolidated.token_store.get()
        headers = {"Authorization": f"Bearer {token}"}
        response = client.get("/api/review-data", headers=headers)
        assert response.status_code == 200
        payload = response.json()
        assert payload["knowledge_base_complete"] is True
        assert len(payload["entries"]) == 11
        assert all(entry["approved"] and entry["review_status"] == "approved" for entry in payload["entries"])
        assert all(
            len(entry["review_details"]["merged_candidate_ids"]) >= 1
            for entry in payload["entries"]
        )
        locked = client.post(
            f"/api/review/{payload['entries'][0]['id']}",
            headers=headers,
            json={
                "decision": "approve",
                "reviewed_by": "Test Reviewer",
                "verified": True,
                "note": "Already approved.",
            },
        )
        assert locked.status_code == 409
    with sqlite3.connect(consolidated.db_path) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM knowledge_entries WHERE approved=1"
        ).fetchone()[0] == 11
        assert db.execute(
            "SELECT COUNT(*) FROM knowledge_consolidation_links"
        ).fetchone()[0] == 14
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_changed_source_disallows_approval_and_removes_current_knowledge(tmp_path):
    root, source, candidates = _workspace(tmp_path)
    sandbox = _sandbox(tmp_path, root, candidates)
    with _client(sandbox) as client:
        token = sandbox.token_store.get()
        headers = {"Authorization": f"Bearer {token}"}
        entries = client.get("/api/review-data", headers=headers).json()["entries"]
        entry = entries[0]
        approved = client.post(
            f"/api/review/{entry['id']}",
            headers=headers,
            json={
                "decision": "approve",
                "reviewed_by": "verified reviewer",
                "verified": True,
                "note": "Approved exact staged version.",
            },
        )
        assert approved.status_code == 200
        source.write_text(source.read_text(encoding="utf-8") + "\nChanged after staging.\n", encoding="utf-8")
        stale = client.get("/api/review-data", headers=headers).json()["entries"]
        stale_entry = next(item for item in stale if item["id"] == entry["id"])
        assert stale_entry["source_current"] is False
        response = client.post(
            f"/api/review/{entry['id']}",
            headers=headers,
            json={
                "decision": "approve",
                "reviewed_by": "verified reviewer",
                "verified": True,
                "note": "",
            },
        )
        assert response.status_code == 409
    assert stale_entry["approved"] == 1
    assert current_approved_knowledge([stale_entry], root) == []


def test_sandbox_has_no_email_or_automation_routes_and_requires_isolated_path(tmp_path):
    root, _source, candidates = _workspace(tmp_path)
    sandbox = _sandbox(tmp_path, root, candidates)
    app = create_app(sandbox)
    routes = {route.path for route in app.routes}
    assert routes == {"/", "/api/review-data", "/api/review/{entry_id}", "/static"}

    production = tmp_path / "production.sqlite3"
    production.write_bytes(b"untouched production sentinel")
    with pytest.raises(SandboxSafetyError):
        ReviewSandbox(
            source_root=root,
            directory=production.parent,
            seed_path=production.parent / "review_seed.json",
            marker_path=production.parent / "marker",
            token_path=production.parent / "token",
            production_db=production,
        )
    assert production.read_bytes() == b"untouched production sentinel"


def test_existing_unmarked_database_is_refused(tmp_path):
    root, _source, candidates = _workspace(tmp_path)
    sandbox = _sandbox(tmp_path, root, candidates)
    sandbox.db_path.write_bytes(b"not an owned sandbox")
    with pytest.raises(SandboxSafetyError, match="no sandbox marker"):
        sandbox._ensure_marker()


def test_changed_seed_does_not_overwrite_existing_review_database(tmp_path):
    root, _source, candidates = _workspace(tmp_path)
    sandbox = _sandbox(tmp_path, root, candidates)
    with _client(sandbox):
        pass
    with sqlite3.connect(sandbox.db_path) as db:
        before = db.execute("SELECT COUNT(*) FROM knowledge_entries").fetchone()[0]
    seed = json.loads(sandbox.seed_path.read_text(encoding="utf-8"))
    seed["owner_confirmation"]["text"] = "A changed synthetic statement."
    sandbox.seed_path.write_text(json.dumps(seed), encoding="utf-8")
    with pytest.raises(SandboxSafetyError, match="seed changed"):
        import asyncio

        asyncio.run(sandbox.initialize())
    with sqlite3.connect(sandbox.db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM knowledge_entries").fetchone()[0] == before
