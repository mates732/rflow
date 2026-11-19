import pytest
import pytest_asyncio

from sellbird import project_files
from sellbird.state import StateManager


@pytest_asyncio.fixture
async def project_state(tmp_path):
    state = StateManager(str(tmp_path / "project-files.db"))
    await state.init_db()
    root = tmp_path / "project"
    (root / "docs").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / ".git").mkdir()
    (root / "docs" / "guide.md").write_text(
        "Project access is read only.\nPause All persists in SQLite.",
        encoding="utf-8",
    )
    (root / "docs" / ".env").write_text("API_KEY='not-a-real-credential'", encoding="utf-8")
    (root / "docs" / "config.md").write_text(
        'API_KEY = "abcdefghijklmnopqrstuvwx"', encoding="utf-8")
    (root / "docs" / "oversized.md").write_text(
        "x" * (project_files.MAX_FILE_BYTES + 1), encoding="utf-8")
    (root / ".git" / "private.md").write_text("must not be indexed", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("outside the allowed project root", encoding="utf-8")
    (root / "docs" / "escape.md").symlink_to(outside)
    project_files_root = root
    return state, project_files_root, outside


@pytest.fixture
def project_root(project_state, monkeypatch):
    _, root, _ = project_state
    monkeypatch.setattr(project_files, "project_root", lambda: root)
    return root


def test_project_paths_fail_closed_for_secrets_and_traversal(project_root):
    for path in (
        ".env", "docs/.env", "docs/../README.md", "../outside.md",
        "/etc/passwd", "sellbird.yaml", ".git/private.md",
    ):
        with pytest.raises(project_files.ProjectFileError):
            project_files.read_project_file(path)

    with pytest.raises(project_files.ProjectFileError, match="safe regular file"):
        project_files.read_project_file("docs/escape.md")
    with pytest.raises(project_files.ProjectFileError, match="size limit"):
        project_files.read_project_file("docs/oversized.md")
    with pytest.raises(project_files.ProjectFileError, match="credential denylist"):
        project_files.read_project_file("docs/config.md")


@pytest.mark.asyncio
async def test_index_records_metadata_searches_and_reads_without_storing_content(
    project_state, project_root
):
    state, _, _ = project_state
    report = await project_files.index_project_files(state)
    assert report["indexed"] == 1
    assert report["skipped"] == 3
    rows = await project_files.project_file_sources(state)
    indexed = next(row for row in rows if row["path"] == "docs/guide.md")
    assert indexed["status"] == "indexed"
    assert indexed["file_size"] > 0 and len(indexed["sha256"]) == 64
    denied = next(row for row in rows if row["path"] == "docs/config.md")
    assert denied["status"] == "skipped"
    assert "abcdefghijklmnopqrstuvwx" not in str(rows)

    matches = await project_files.search_project_files(state, "Pause All SQLite")
    assert matches[0]["path"] == "docs/guide.md"
    assert matches[0]["excerpts"][0]["line"] == 2
    read = await project_files.read_indexed_file(state, "docs/guide.md")
    assert "Pause All persists in SQLite." in read["content"]

    (project_root / "docs" / "guide.md").write_text("changed after index", encoding="utf-8")
    with pytest.raises(project_files.ProjectFileError, match="changed since indexing"):
        await project_files.read_indexed_file(state, "docs/guide.md")


@pytest.mark.asyncio
async def test_project_search_rejects_empty_or_unsearchable_queries(project_state, project_root):
    state, _, _ = project_state
    await project_files.index_project_files(state)
    with pytest.raises(project_files.ProjectFileError):
        await project_files.search_project_files(state, "")
    with pytest.raises(project_files.ProjectFileError):
        await project_files.search_project_files(state, "x")
