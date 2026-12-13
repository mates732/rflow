"""Loopback-only, isolated review app for local knowledge candidates."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sqlite3
import stat
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from rflow.dashboard_auth import DashboardGuard, TokenStore, is_loopback
from rflow.knowledge_ingest import (
    SOURCE_OF_TRUTH_SOURCE,
    knowledge_source_is_current,
    preview_knowledge_sources,
)
from rflow.paths import PROJECT_ROOT
from rflow.state import DB_PATH as PRODUCTION_DB_PATH
from rflow.state import MIGRATIONS, StateManager

SANDBOX_DIR = PROJECT_ROOT / "data" / "knowledge-review-isolated"
SANDBOX_DB = SANDBOX_DIR / "knowledge-review.sqlite3"
SANDBOX_SEED = SANDBOX_DIR / "review_seed.json"
SANDBOX_MARKER = SANDBOX_DIR / "ISOLATED-TEST-DATABASE"
SANDBOX_TOKEN = SANDBOX_DIR / "dashboard-token"
WEB_DIR = Path(__file__).resolve().parent / "web"
MARKER_TEXT = "R FLOW KNOWLEDGE REVIEW SANDBOX v1\n"
PREPARATION_STATES = {"ready_for_review", "needs_revision"}
REVIEW_DECISIONS = {
    "approve": "approved",
    "reject": "rejected",
    "needs_revision": "needs_revision",
    "keep_pending": "pending",
}
SOURCE_ID_RE = re.compile(r"[a-f0-9]{64}\Z")


class SandboxSafetyError(RuntimeError):
    """The isolated review environment cannot prove its data path is safe."""


class ReviewSandbox:
    def __init__(
        self,
        *,
        source_root: Path = PROJECT_ROOT,
        directory: Path = SANDBOX_DIR,
        seed_path: Path = SANDBOX_SEED,
        marker_path: Path = SANDBOX_MARKER,
        token_path: Path = SANDBOX_TOKEN,
        production_db: Path = PRODUCTION_DB_PATH,
        expected_candidate_count: int = 14,
    ):
        self.source_root = Path(source_root)
        self.directory = Path(directory)
        self.db_path = self.directory / "knowledge-review.sqlite3"
        self.seed_path = Path(seed_path)
        self.marker_path = Path(marker_path)
        self.token_store = TokenStore(token_path)
        self.production_db = Path(production_db)
        self.expected_candidate_count = expected_candidate_count
        self._assert_isolated_path()
        self.state = StateManager(
            str(self.db_path),
            environment="test",
            test_root=self.directory.resolve(strict=False),
        )
        self._initialized = False
        self._consolidated_entry_ids: set[str] | None = None

    @property
    def is_consolidated(self) -> bool:
        return self._consolidated_entry_ids is not None

    def _assert_isolated_path(self) -> None:
        if self.directory.is_symlink() or self.db_path.is_symlink():
            raise SandboxSafetyError("Sandbox directory or database must not be a symlink.")
        if self.seed_path.is_symlink() or self.marker_path.is_symlink():
            raise SandboxSafetyError("Sandbox seed and marker must not be symlinks.")
        root = self.directory.resolve(strict=False)
        target = self.db_path.resolve(strict=False)
        production = self.production_db.resolve(strict=False)
        if target == production:
            raise SandboxSafetyError("Refusing to use the production database path.")
        if target.parent != root or root == production.parent:
            raise SandboxSafetyError("Review database is not physically isolated.")
        if self.db_path.exists() and self.production_db.exists():
            try:
                if os.path.samefile(self.db_path, self.production_db):
                    raise SandboxSafetyError("Review database aliases the production database.")
            except OSError as exc:
                raise SandboxSafetyError("Could not verify database file identity.") from exc
        if self.db_path.exists() and os.name != "nt":
            info = self.db_path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
                raise SandboxSafetyError(
                    "Review database must be a regular, singly linked file owned by this user."
                )
            if stat.S_IMODE(info.st_mode) & 0o077:
                os.chmod(self.db_path, 0o600)
                if stat.S_IMODE(self.db_path.stat().st_mode) & 0o077:
                    raise SandboxSafetyError("Review database must be owner-only.")
        if self.seed_path.resolve(strict=False).parent != root:
            raise SandboxSafetyError("Review seed must remain inside the isolated directory.")
        if self.marker_path.resolve(strict=False).parent != root:
            raise SandboxSafetyError("Sandbox marker must remain inside the isolated directory.")

    def _ensure_private_directory(self) -> None:
        self._assert_isolated_path()
        if not self.directory.exists():
            self.directory.mkdir(mode=0o700, parents=True)
        info = self.directory.stat()
        if os.name != "nt":
            if info.st_uid != os.geteuid():
                raise SandboxSafetyError("Sandbox directory must belong to the current user.")
            if stat.S_IMODE(info.st_mode) & 0o077:
                os.chmod(self.directory, 0o700)
                if stat.S_IMODE(self.directory.stat().st_mode) & 0o077:
                    raise SandboxSafetyError("Sandbox directory must be owner-only.")

    def _ensure_marker(self) -> None:
        self._assert_isolated_path()
        if self.db_path.exists() and not self.marker_path.exists():
            raise SandboxSafetyError(
                "An existing database has no sandbox marker; refusing to initialize it."
            )
        if not self.marker_path.exists():
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self.marker_path, flags, 0o600)
            try:
                os.write(fd, MARKER_TEXT.encode("ascii"))
                os.fsync(fd)
            finally:
                os.close(fd)
        marker_info = self.marker_path.stat()
        if os.name != "nt":
            if (not stat.S_ISREG(marker_info.st_mode)
                    or marker_info.st_uid != os.geteuid()
                    or marker_info.st_nlink != 1):
                raise SandboxSafetyError("Sandbox marker must be a private regular file.")
            if stat.S_IMODE(marker_info.st_mode) & 0o077:
                os.chmod(self.marker_path, 0o600)
        if self.marker_path.read_text(encoding="ascii") != MARKER_TEXT:
            raise SandboxSafetyError("Sandbox marker is invalid.")

    def _load_seed(self) -> tuple[dict, str]:
        self._assert_isolated_path()
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(self.seed_path, flags)
        except FileNotFoundError as exc:
            raise SandboxSafetyError(f"Missing isolated review seed: {self.seed_path}") from exc
        except OSError as exc:
            raise SandboxSafetyError("Review seed cannot be opened safely.") from exc
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise SandboxSafetyError("Review seed must be a regular file.")
            if os.name != "nt":
                if info.st_uid != os.geteuid() or info.st_nlink != 1:
                    raise SandboxSafetyError("Review seed must belong only to this user.")
                if stat.S_IMODE(info.st_mode) & 0o077:
                    os.fchmod(fd, 0o600)
            with os.fdopen(fd, "rb", closefd=False) as seed_file:
                raw = seed_file.read()
        finally:
            os.close(fd)
        try:
            seed = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SandboxSafetyError("Review seed is not valid UTF-8 JSON.") from exc
        if not isinstance(seed, dict):
            raise SandboxSafetyError("Review seed must be an object.")
        confirmation = seed.get("owner_confirmation")
        overrides = seed.get("overrides")
        flags = seed.get("preparation_flags")
        if (not isinstance(confirmation, dict) or not isinstance(overrides, dict)
                or not isinstance(flags, dict)):
            raise SandboxSafetyError("Review seed is missing required review metadata.")
        if (not isinstance(confirmation.get("date"), str)
                or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", confirmation["date"])
                or not isinstance(confirmation.get("text"), str)
                or not confirmation["text"].strip()):
            raise SandboxSafetyError("Owner confirmation needs an exact date and text.")
        for candidate_id, override in overrides.items():
            if not SOURCE_ID_RE.fullmatch(str(candidate_id)) or not isinstance(override, dict):
                raise SandboxSafetyError("Review seed contains an invalid candidate override.")
            if set(override) - {
                "title", "category", "content", "owner_confirmation",
                "source_ref_note",
            }:
                raise SandboxSafetyError("Review seed contains an unsupported override field.")
            if not all(isinstance(override.get(key), str)
                       for key in ("title", "category", "content")):
                raise SandboxSafetyError("Candidate overrides need title, category, and content.")
            if override.get("owner_confirmation") not in (True, False):
                raise SandboxSafetyError("Owner confirmation flag must be boolean.")
            if not isinstance(override.get("source_ref_note", ""), str):
                raise SandboxSafetyError("Owner provenance note must be text.")
        if any(
            not SOURCE_ID_RE.fullmatch(str(candidate_id))
            or status not in PREPARATION_STATES
            for candidate_id, status in flags.items()
        ):
            raise SandboxSafetyError("Review seed contains an invalid preparation status.")
        return seed, hashlib.sha256(raw).hexdigest()

    def _read_db_metadata(self) -> tuple[int, str, int]:
        self._assert_isolated_path()
        uri = self.db_path.resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True) as db:
            version = int(db.execute("PRAGMA user_version").fetchone()[0])
            integrity = str(db.execute("PRAGMA integrity_check").fetchone()[0])
            count = int(db.execute(
                "SELECT COUNT(*) FROM knowledge_entries"
            ).fetchone()[0])
        return version, integrity, count

    def _preflight_existing_seed(self, seed_hash: str) -> None:
        self._assert_isolated_path()
        if not self.db_path.exists():
            return
        uri = self.db_path.resolve().as_uri() + "?mode=ro"
        try:
            with sqlite3.connect(uri, uri=True) as db:
                tables = {
                    row[0] for row in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                if "review_sandbox_state" not in tables:
                    return
                current = db.execute(
                    "SELECT value FROM review_sandbox_state WHERE key='seed_sha256'"
                ).fetchone()
        except sqlite3.Error as exc:
            raise SandboxSafetyError("Existing isolated database cannot be read safely.") from exc
        if current and current[0] != seed_hash:
            raise SandboxSafetyError(
                "Review seed changed after initialization; refusing to overwrite review data."
            )

    async def initialize(self) -> None:
        self._assert_isolated_path()
        self._ensure_private_directory()
        self._assert_isolated_path()
        seed, seed_hash = self._load_seed()
        preview = preview_knowledge_sources(self.source_root)
        candidates = [
            item for item in preview["candidates"]
            if item["source_path"] == SOURCE_OF_TRUTH_SOURCE and item["stageable"]
        ]
        if len(candidates) != self.expected_candidate_count:
            raise SandboxSafetyError(
                f"Expected {self.expected_candidate_count} Source of Truth candidates; "
                f"found {len(candidates)}."
            )
        by_candidate = {item["candidate_id"]: item for item in candidates}
        if not set(seed["overrides"]).issubset(by_candidate):
            raise SandboxSafetyError("A seeded candidate no longer matches the source preview.")
        if not set(seed["preparation_flags"]).issubset(by_candidate):
            raise SandboxSafetyError("A preparation flag references a missing candidate.")

        self._ensure_marker()
        self._assert_isolated_path()
        self._preflight_existing_seed(seed_hash)
        self._assert_isolated_path()
        await self.state.init_db()
        self._assert_isolated_path()
        if self.db_path.exists() and os.name != "nt":
            os.chmod(self.db_path, 0o600)

        self._assert_isolated_path()
        with sqlite3.connect(self.db_path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS review_sandbox_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS review_sandbox_details (
                    entry_id TEXT PRIMARY KEY,
                    candidate_id TEXT NOT NULL UNIQUE,
                    original_content TEXT NOT NULL,
                    recommended_content TEXT NOT NULL,
                    preparation_status TEXT NOT NULL,
                    owner_confirmation_date TEXT NOT NULL DEFAULT '',
                    owner_confirmation_text TEXT NOT NULL DEFAULT '',
                    source_ref_note TEXT NOT NULL DEFAULT '',
                    original_content_sha256 TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS knowledge_consolidation_batches (
                    batch_id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    approved_at TEXT NOT NULL,
                    decision_source TEXT NOT NULL,
                    source_document_sha256 TEXT NOT NULL,
                    source_candidate_count INTEGER NOT NULL,
                    consolidated_count INTEGER NOT NULL,
                    note TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS knowledge_consolidation_links (
                    batch_id TEXT NOT NULL,
                    final_entry_id TEXT NOT NULL,
                    source_entry_id TEXT NOT NULL,
                    source_candidate_id TEXT NOT NULL,
                    source_order INTEGER NOT NULL,
                    source_content_sha256 TEXT NOT NULL,
                    merge_note TEXT NOT NULL,
                    PRIMARY KEY(batch_id, source_entry_id),
                    UNIQUE(batch_id, source_candidate_id)
                )
            """)
            current = db.execute(
                "SELECT value FROM review_sandbox_state WHERE key='seed_sha256'"
            ).fetchone()
            complete = db.execute(
                "SELECT value FROM review_sandbox_state WHERE key='complete'"
            ).fetchone()
            if current and current[0] != seed_hash:
                raise SandboxSafetyError(
                    "Review seed changed after initialization; refusing to overwrite review data."
                )
            if not complete or complete[0] != "yes":
                db.execute(
                    "INSERT OR REPLACE INTO review_sandbox_state(key,value) "
                    "VALUES ('seed_sha256',?)",
                    (seed_hash,),
                )
                db.execute(
                    "INSERT OR REPLACE INTO review_sandbox_state(key,value) "
                    "VALUES ('complete','preparing')"
                )
            db.commit()

        existing = await self.state.list_knowledge_entries()
        expected_entry_ids = {"source-" + candidate_id for candidate_id in by_candidate}
        with sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True) as db:
            consolidation = db.execute(
                "SELECT value FROM review_sandbox_state WHERE key='consolidation_complete'"
            ).fetchone()
        if consolidation and consolidation[0] == "preparing":
            raise SandboxSafetyError("Knowledge consolidation is incomplete and requires recovery.")
        if consolidation and consolidation[0] == "yes":
            self._validate_consolidated_state(existing, expected_entry_ids, candidates)
            self._initialized = True
            return
        if existing and {item["id"] for item in existing} - expected_entry_ids:
            raise SandboxSafetyError("Unexpected knowledge row in isolated review database.")
        if complete and complete[0] == "yes":
            if {item["id"] for item in existing} != expected_entry_ids:
                raise SandboxSafetyError("Completed review database has an unexpected candidate set.")
            self._assert_isolated_path()
            with sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True) as db:
                details_count = int(db.execute(
                    "SELECT COUNT(*) FROM review_sandbox_details"
                ).fetchone()[0])
            version, integrity, count = self._read_db_metadata()
            if (version != len(MIGRATIONS) or integrity != "ok"
                    or count != self.expected_candidate_count
                    or details_count != self.expected_candidate_count):
                raise SandboxSafetyError("Completed isolated database failed schema or integrity checks.")
            self._initialized = True
            return

        owner_confirmation = seed["owner_confirmation"]
        owner_date = str(owner_confirmation.get("date") or "")
        owner_text = str(owner_confirmation.get("text") or "")
        for candidate in candidates:
            entry_id = "source-" + candidate["candidate_id"]
            if not any(item["id"] == entry_id for item in existing):
                self._assert_isolated_path()
                await self.state.stage_knowledge_entry(
                    entry_id,
                    candidate["title"],
                    candidate["category"],
                    candidate["content"],
                    source_ref=candidate["source_ref"],
                    source_path=candidate["source_path"],
                    source_section=candidate["source_section"],
                    source_sha256=candidate["source_sha256"],
                    ingested_at=preview["generated_at"],
                )

        entries = {item["id"]: item for item in await self.state.list_knowledge_entries()}
        for candidate in candidates:
            candidate_id = candidate["candidate_id"]
            entry_id = "source-" + candidate_id
            entry = entries[entry_id]
            override = seed["overrides"].get(candidate_id, {})
            desired_content = override.get("content", candidate["content"])
            desired_title = override.get("title", candidate["title"])
            desired_category = override.get("category", candidate["category"])
            include_owner = override.get("owner_confirmation", False)
            source_ref = candidate["source_ref"]
            source_note = override.get("source_ref_note", "")
            if include_owner:
                source_ref += (
                    f"; Owner confirmation in this conversation ({owner_date}): "
                    f"{owner_text}"
                )
            if source_note:
                source_ref += f"; {source_note}"
            if len(source_ref) > 1000:
                raise SandboxSafetyError("Combined source provenance exceeds the allowed length.")
            if (entry["content"] != desired_content or entry["title"] != desired_title
                    or entry["category"] != desired_category
                    or entry["source_ref"] != source_ref):
                if entry["approved"] or entry["review_status"] != "pending":
                    raise SandboxSafetyError(
                        "A partially initialized sandbox contains a reviewed candidate."
                    )
                self._assert_isolated_path()
                await self.state.save_knowledge_entry(
                    entry_id,
                    desired_title,
                    desired_category,
                    desired_content,
                    source_ref=source_ref,
                    source_path=candidate["source_path"],
                    source_section=candidate["source_section"],
                    source_sha256=candidate["source_sha256"],
                    ingested_at=entry["ingested_at"],
                    change_actor="isolated sandbox preparation",
                )

            self._assert_isolated_path()
            with sqlite3.connect(self.db_path) as db:
                db.execute(
                    """INSERT OR IGNORE INTO review_sandbox_details
                       (entry_id,candidate_id,original_content,recommended_content,
                        preparation_status,owner_confirmation_date,owner_confirmation_text,
                        source_ref_note,original_content_sha256,created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (
                        entry_id,
                        candidate_id,
                        candidate["content"],
                        desired_content,
                        seed["preparation_flags"].get(candidate_id, "ready_for_review"),
                        owner_date if include_owner else "",
                        owner_text if include_owner else "",
                        source_note,
                        hashlib.sha256(candidate["content"].encode("utf-8")).hexdigest(),
                        preview["generated_at"],
                    ),
                )
                db.commit()

        entries = await self.state.list_knowledge_entries()
        if (len(entries) != self.expected_candidate_count
                or any(entry["approved"] or entry["review_status"] != "pending"
                       or entry["verification_status"] != "unverified"
                       for entry in entries)):
            raise SandboxSafetyError("Candidates must start pending and unverified.")
        self._assert_isolated_path()
        with sqlite3.connect(self.db_path) as db:
            db.execute(
                "INSERT OR REPLACE INTO review_sandbox_state(key,value) "
                "VALUES ('complete','yes')"
            )
            db.commit()
        version, integrity, count = self._read_db_metadata()
        self._assert_isolated_path()
        with sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True) as db:
            details_count = int(db.execute(
                "SELECT COUNT(*) FROM review_sandbox_details"
            ).fetchone()[0])
        if (version != len(MIGRATIONS) or integrity != "ok"
                or count != self.expected_candidate_count
                or details_count != self.expected_candidate_count):
            raise SandboxSafetyError("Isolated database failed schema or integrity checks.")
        self._initialized = True

    def _validate_consolidated_state(
        self, entries: list[dict], expected_source_ids: set[str], candidates: list[dict],
    ) -> None:
        self._assert_isolated_path()
        try:
            with sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True) as db:
                db.row_factory = sqlite3.Row
                batches = [
                    dict(row) for row in db.execute(
                        "SELECT * FROM knowledge_consolidation_batches"
                    )
                ]
                links = [
                    dict(row) for row in db.execute(
                        "SELECT * FROM knowledge_consolidation_links ORDER BY source_order"
                    )
                ]
                detail_count = int(db.execute(
                    "SELECT COUNT(*) FROM review_sandbox_details"
                ).fetchone()[0])
                integrity = str(db.execute("PRAGMA integrity_check").fetchone()[0])
                version = int(db.execute("PRAGMA user_version").fetchone()[0])
        except sqlite3.Error as exc:
            raise SandboxSafetyError("Consolidated knowledge audit data is unavailable.") from exc

        if len(batches) != 1 or len(links) != self.expected_candidate_count:
            raise SandboxSafetyError("Consolidation audit is incomplete.")
        batch = batches[0]
        if (batch["source_candidate_count"] != self.expected_candidate_count
                or batch["consolidated_count"] != 11
                or not batch["owner"].strip()):
            raise SandboxSafetyError("Consolidation approval metadata is invalid.")
        if {link["source_entry_id"] for link in links} != expected_source_ids:
            raise SandboxSafetyError("Consolidation does not link every original candidate.")
        candidate_ids = {item["candidate_id"] for item in candidates}
        if {link["source_candidate_id"] for link in links} != candidate_ids:
            raise SandboxSafetyError("Consolidation candidate IDs do not match the source.")
        final_ids = {link["final_entry_id"] for link in links}
        by_id = {entry["id"]: entry for entry in entries}
        if (len(final_ids) != 11 or final_ids & expected_source_ids
                or set(by_id) != final_ids | expected_source_ids
                or any(link["batch_id"] != batch["batch_id"] for link in links)):
            raise SandboxSafetyError("Consolidation must contain exactly eleven final entries.")

        source_entries = [by_id.get(entry_id) for entry_id in expected_source_ids]
        final_entries = [by_id.get(entry_id) for entry_id in final_ids]
        if (any(entry is None for entry in source_entries)
                or any(entry is None for entry in final_entries)):
            raise SandboxSafetyError("Consolidation references a missing knowledge entry.")
        if any(entry["approved"] or entry["review_status"] != "pending"
               or entry["verification_status"] != "unverified"
               for entry in source_entries):
            raise SandboxSafetyError("Original candidates must remain unapproved.")
        if any(not entry["approved"] or entry["review_status"] != "approved"
               or entry["verification_status"] != "operator_verified"
               for entry in final_entries):
            raise SandboxSafetyError("Every consolidated entry must be owner-approved.")
        if any(
            hashlib.sha256(by_id[link["source_entry_id"]]["content"].encode("utf-8")).hexdigest()
            != link["source_content_sha256"]
            or link["source_candidate_id"] != link["source_entry_id"].removeprefix("source-")
            for link in links
        ):
            raise SandboxSafetyError("A consolidation source link does not match its original entry.")
        if detail_count != len(entries) or len(entries) != self.expected_candidate_count + 11:
            raise SandboxSafetyError("Consolidated review metadata count is invalid.")
        if integrity != "ok" or version != len(MIGRATIONS):
            raise SandboxSafetyError("Consolidated database failed schema or integrity checks.")

        source_digest = hashlib.sha256(
            (self.source_root / SOURCE_OF_TRUTH_SOURCE).read_bytes()
        ).hexdigest()
        if batch["source_document_sha256"] != source_digest:
            raise SandboxSafetyError("The consolidated knowledge source has changed.")
        for entry in final_entries:
            if not knowledge_source_is_current(entry, self.source_root):
                raise SandboxSafetyError("A consolidated knowledge source is stale.")
        with sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True) as db:
            for entry in final_entries:
                count = db.execute(
                    """SELECT COUNT(*) FROM knowledge_review_history
                       WHERE entry_id=? AND decision='approved'
                         AND reviewed_by=? AND content_sha256=?""",
                    (
                        entry["id"], batch["owner"],
                        hashlib.sha256(entry["content"].encode("utf-8")).hexdigest(),
                    ),
                ).fetchone()[0]
                if count != 1:
                    raise SandboxSafetyError("A consolidated approval audit event is missing.")
        self._consolidated_entry_ids = final_ids

    async def list_entries(self) -> list[dict]:
        self._assert_isolated_path()
        if not self._initialized:
            raise SandboxSafetyError("Review sandbox has not been initialized.")
        entries = await self.state.list_knowledge_entries()
        if self._consolidated_entry_ids is not None:
            entries = [
                entry for entry in entries
                if entry["id"] in self._consolidated_entry_ids
            ]
        details_path = self.db_path.resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(details_path, uri=True) as db:
            db.row_factory = sqlite3.Row
            details = {
                row["entry_id"]: dict(row)
                for row in db.execute("SELECT * FROM review_sandbox_details")
            }
        history = await self.state.list_knowledge_review_history()
        by_entry: dict[str, list[dict]] = {}
        for event in history:
            by_entry.setdefault(event["entry_id"], []).append(event)
        results = []
        for entry in entries:
            candidate = details.get(entry["id"])
            if candidate is None:
                raise SandboxSafetyError("Candidate is missing its review metadata.")
            raw_note = candidate.get("source_ref_note", "")
            try:
                note_data = json.loads(raw_note)
            except (TypeError, json.JSONDecodeError):
                note_data = None
            if isinstance(note_data, dict):
                candidate["provenance_note"] = str(note_data.get("provenance_note") or "")
                questions = note_data.get("unresolved_questions", [])
                if not isinstance(questions, list) or any(
                    not isinstance(question, str) for question in questions
                ):
                    raise SandboxSafetyError("Candidate unresolved questions are invalid.")
                candidate["unresolved_questions"] = questions
                candidate["candidate_order"] = int(note_data.get("candidate_order") or 0)
                merged_ids = note_data.get("merged_candidate_ids", [])
                if not isinstance(merged_ids, list) or any(
                    not isinstance(candidate_id, str) for candidate_id in merged_ids
                ):
                    raise SandboxSafetyError("Consolidation candidate links are invalid.")
                candidate["merged_candidate_ids"] = merged_ids
                candidate["merge_note"] = str(note_data.get("merge_note") or "")
            else:
                candidate["provenance_note"] = raw_note
                candidate["unresolved_questions"] = []
                candidate["candidate_order"] = 0
                candidate["merged_candidate_ids"] = []
                candidate["merge_note"] = ""
            entry["source_current"] = knowledge_source_is_current(entry, self.source_root)
            entry["content_sha256"] = hashlib.sha256(
                entry["content"].encode("utf-8")
            ).hexdigest()
            entry["review_history"] = by_entry.get(entry["id"], [])
            entry["review_details"] = candidate
            entry["sandbox_label"] = "TEST / ISOLATED"
            entry["auto_reply_allowed"] = False
            match = re.search(r"\blines (\d+)-", entry["source_ref"])
            entry["source_order"] = candidate["candidate_order"] or (
                int(match.group(1)) if match else 1000
            )
            results.append(entry)
        return sorted(results, key=lambda item: (item["source_order"], item["id"]))

    async def review(self, entry_id: str, body: object) -> tuple[dict, int]:
        expected = {"decision", "reviewed_by", "verified", "note"}
        if (not isinstance(body, dict) or set(body) != expected
                or not isinstance(body.get("decision"), str)
                or not isinstance(body.get("reviewed_by"), str)
                or not isinstance(body.get("verified"), bool)
                or not isinstance(body.get("note"), str)):
            return {"success": False, "message": "Review fields are invalid."}, 400
        decision = body["decision"]
        if decision not in REVIEW_DECISIONS:
            return {"success": False, "message": "Unknown review decision."}, 400
        reviewer = body["reviewed_by"].strip()
        note = body["note"].strip()
        if not reviewer or len(reviewer) > 200:
            return {"success": False, "message": "Enter your real name; it is not prefilled."}, 400
        if len(note) > 2000:
            return {"success": False, "message": "Review note is too long."}, 400
        if (decision == "approve") != body["verified"]:
            return {
                "success": False,
                "message": "Approval requires explicit confirmation; other decisions must not verify.",
            }, 400
        if self._consolidated_entry_ids is not None:
            return {
                "success": False,
                "message": "The isolated knowledge base is finalized; individual review is locked.",
            }, 409
        entries = await self.list_entries()
        entry = next((item for item in entries if item["id"] == entry_id), None)
        if entry is None:
            return {"success": False, "message": "Candidate not found."}, 404
        if decision == "approve" and not entry["source_current"]:
            return {"success": False, "message": "Source changed or is unavailable."}, 409
        self._assert_isolated_path()
        updated = await self.state.review_knowledge_entry(
            entry_id,
            REVIEW_DECISIONS[decision],
            verification_status="operator_verified" if decision == "approve" else "unverified",
            reviewed_by=reviewer,
            note=note,
            source_root=self.source_root if decision == "approve" else None,
        )
        if not updated:
            return {"success": False, "message": "Review was not recorded."}, 409
        return {"success": True, "decision": decision}, 200


def create_app(sandbox: ReviewSandbox | None = None) -> FastAPI:
    sandbox = sandbox or ReviewSandbox()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await sandbox.initialize()
        yield

    app = FastAPI(
        title="R FLOW Knowledge Review — TEST / ISOLATED",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.add_middleware(DashboardGuard, store=sandbox.token_store)

    @app.get("/", response_class=HTMLResponse)
    async def review_page():
        return (WEB_DIR / "knowledge-review.html").read_text(encoding="utf-8")

    @app.get("/api/review-data")
    async def review_data():
        try:
            return {
                "label": "TEST / ISOLATED",
                "email_enabled": False,
                "ai_enabled": False,
                "automation_enabled": False,
                "knowledge_base_complete": sandbox.is_consolidated,
                "entries": await sandbox.list_entries(),
            }
        except (OSError, sqlite3.Error, SandboxSafetyError) as exc:
            return JSONResponse(
                {"success": False, "message": f"Isolated review data unavailable: {type(exc).__name__}"},
                status_code=503,
            )

    @app.post("/api/review/{entry_id}")
    async def review_entry(entry_id: str, request: Request):
        try:
            body = await request.json()
        except ValueError:
            body = None
        result, status_code = await sandbox.review(entry_id, body)
        return JSONResponse(result, status_code=status_code)

    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
    return app


def render_review_txt(entries: list[dict]) -> str:
    """Render the local decision sheet without truncating candidate content."""
    if len(entries) != 14:
        raise ValueError("the review sheet requires exactly fourteen candidates")
    ordered = sorted(
        entries,
        key=lambda item: (
            int(item.get("source_order") or 1000),
            item.get("id", ""),
        ),
    )
    sections = []
    summary = []
    for number, entry in enumerate(ordered, start=1):
        details = entry.get("review_details") or {}
        title = str(entry.get("title") or "").strip()
        entry_id = str(entry.get("id") or "").strip()
        category = str(entry.get("category") or "").strip()
        original = str(details.get("original_content") or "").strip()
        recommended = str(details.get("recommended_content") or "").strip()
        source_ref = str(entry.get("source_ref") or "").strip()
        source_path = str(entry.get("source_path") or "").strip()
        source_section = str(entry.get("source_section") or "").strip()
        if not all((title, entry_id, category, original, recommended, source_ref, source_path)):
            raise ValueError(f"candidate {entry_id or number} is missing complete review content")
        questions = details.get("unresolved_questions") or []
        if not isinstance(questions, list) or any(not isinstance(item, str) for item in questions):
            raise ValueError(f"candidate {entry_id} has invalid unresolved questions")
        provenance = str(details.get("provenance_note") or "").strip()
        owner_text = str(details.get("owner_confirmation_text") or "").strip()
        owner_date = str(details.get("owner_confirmation_date") or "").strip()
        if owner_text:
            owner_record = f"Potvrzení vlastníka ({owner_date}): {owner_text}"
            provenance = "\n".join(part for part in (provenance, owner_record) if part)
        question_text = "\n".join(f"- {item}" for item in questions) if questions else "Žádné."
        source_hash = str(entry.get("source_sha256") or "").strip()
        block = (
            f"POLOŽKA {number} / 14\n"
            f"NÁZEV: {title}\n"
            f"ID: {entry_id}\n"
            f"KATEGORIE: {category}\n"
            f"AKTUÁLNÍ STAV: {entry.get('review_status', 'pending')} / "
            f"{entry.get('verification_status', 'unverified')}\n\n"
            f"PŘÍPRAVA: {details.get('preparation_status') or 'ready_for_review'}\n\n"
            f"ZDROJ: {source_path} — {source_section}; {source_ref}\n"
            f"SHA-256 ZDROJE: {source_hash or 'UNKNOWN'}\n"
            f"PROVENIENCE:\n{provenance or 'Zdrojový kandidát; čeká na lidské posouzení.'}\n\n"
            f"PŮVODNÍ ÚPLNÉ ZNĚNÍ:\n{original}\n\n"
            f"NAVRHOVANÉ ÚPLNÉ ZNĚNÍ:\n{recommended}\n\n"
            f"NEVYŘEŠENÉ OTÁZKY:\n{question_text}\n\n"
            "ROZHODNUTÍ VLASTNÍKA:\n"
            "[ ] OK – schvaluji toto přesné znění\n"
            "[ ] NE – neschvaluji, požaduji úpravu"
        )
        sections.append(block)
        summary.append(f"{number}. {entry_id} — pending / unverified")
    return (
        "R FLOW — KOMPLETNÍ PODKLADY K RUČNÍ REVIZI ZNALOSTÍ\n"
        "Zdroj: aktuální docs/SOURCE_OF_TRUTH.md a potvrzení vlastníka uvedená "
        "u příslušných položek.\n"
        "Žádná položka není tímto dokumentem schválena. Každý kandidát čeká na "
        "individuální rozhodnutí vlastníka.\n\n"
        + "\n\n" + ("=" * 78) + "\n\n" + "\n\n".join(sections)
        + "\n\nSOUHRN STAVŮ VŠECH 14 POLOŽEK\n"
        + "\n".join(summary)
        + "\n\nPřehled vytvořen pro ruční rozhodnutí; žádné rozhodnutí nebylo "
        "předvyplněno.\n"
    )


app = create_app()


def _dashboard_url(host: str, port: int) -> str:
    if not is_loopback(host):
        raise SandboxSafetyError("Test dashboard may only bind to a loopback address.")
    if not 1024 <= port <= 65535:
        raise SandboxSafetyError("Use an unprivileged port from 1024 to 65535.")
    return f"http://{host}:{port}/"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the isolated knowledge review dashboard.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5567)
    args = parser.parse_args(argv)
    sandbox = ReviewSandbox()
    sandbox._assert_isolated_path()
    asyncio.run(sandbox.initialize())
    sandbox._assert_isolated_path()
    sandbox.token_store.get()
    url = _dashboard_url(args.host, args.port)
    import uvicorn

    print("R FLOW Knowledge Review — TEST / ISOLATED")
    print(f"Database: {sandbox.db_path}")
    if sandbox.is_consolidated:
        print(f"Schema: v{len(MIGRATIONS)}; entries: 11; approved: 11 (isolated)")
    else:
        print(
            f"Schema: v{len(MIGRATIONS)}; entries: "
            f"{sandbox.expected_candidate_count}; approved: 0 on initial seed"
        )
    print(f"Dashboard: {url}")
    print(f"Unlock with the private token in: {sandbox.token_store.path}")
    print("Do not share the token or paste it into chat.")
    print("No email, AI, campaign, scheduler, or automation routes are available. Stop with Ctrl+C.")
    uvicorn.run(
        create_app(sandbox),
        host=args.host,
        port=args.port,
        log_level="warning",
        proxy_headers=False,
        server_header=False,
        date_header=False,
    )


if __name__ == "__main__":
    main()
