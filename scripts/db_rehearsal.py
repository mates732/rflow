#!/usr/bin/env python3
"""
R FLOW — Database Backup & Restore Rehearsal Script.

Creates an isolated SQLite database with synthetic data, performs a real
file-based backup, restores into a separate database, and verifies data
integrity. Uses ONLY isolated test databases — never touches production.

Usage:
    python3 scripts/db_rehearsal.py [--test-dir /tmp/rflow-db-test]
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

# Ensure we import from the local sellbird package
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sellbird.models.company import Company
from sellbird.models.conversation import Conversation, Message
from sellbird.models.prospect import Prospect
from sellbird.state import StateManager


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def new_id() -> str:
    return uuid.uuid4().hex


# ── Synthetic data factory ──────────────────────────────────────────────

async def seed_synthetic_data(state: StateManager) -> dict:
    """Insert synthetic data representing a real R FLOW workspace.

    Returns a dict of ids for verification after restore.
    """
    ids: dict[str, list[str]] = {
        "companies": [],
        "prospects": [],
        "conversations": [],
        "outbox": [],
        "inbox_messages": [],
        "knowledge_entries": [],
        "settings": [],
        "audit_log": [],
        "company_profiles": [],
        "send_policy": [],
        "ai_budget_config": [],
        "imap_sync_state": [],
    }

    now = utcnow()

    # ── 1. Companies (3 synthetic customers) ──
    companies = [
        Company(
            id=new_id(),
            name="Acme s.r.o.",
            domain="acme.example.test",
            website="https://acme.example.test",
            description="Česká digitální agentura",
            industry="IT",
            company_size="10-50",
            location="Praha",
            source="manual",
            source_url="https://acme.example.test",
            notes="Pilotní zákazník A",
        ),
        Company(
            id=new_id(),
            name="Globex GmbH",
            domain="globex.example.test",
            website="https://globex.example.test",
            description="Německý dodavatel softwaru",
            industry="Software",
            company_size="50-200",
            location="Berlín",
            source="manual",
            source_url="https://globex.example.test",
            notes="Pilotní zákazník B",
        ),
        Company(
            id=new_id(),
            name="Initech Ltd.",
            domain="initech.example.test",
            website="https://initech.example.test",
            description="Konzultační společnost",
            industry="Konzulting",
            company_size="5-10",
            location="Brno",
            source="manual",
            source_url="https://initech.example.test",
            notes="Pilotní zákazník C",
        ),
    ]
    for c in companies:
        cid = await state.add_company(c)
        ids["companies"].append(cid)

    # ── 2. Prospects ──
    prospects = [
        Prospect(
            id=new_id(),
            company_id=ids["companies"][0],
            first_name="Jan",
            last_name="Novák",
            email="jan.novak@acme.example.test",
            email_verified=True,
            email_status="verified",
            title="Ředitel",
            seniority="c_suite",
            department="management",
            source="manual",
            status="replied",
            score=85,
            personalization_notes="Zajímá se o AI recepci",
        ),
        Prospect(
            id=new_id(),
            company_id=ids["companies"][1],
            first_name="Petra",
            last_name="Dvořáková",
            email="petra.dvorakova@globex.example.test",
            email_verified=True,
            email_status="verified",
            title="Manažerka marketingu",
            seniority="director",
            department="marketing",
            source="manual",
            status="contacted",
            score=70,
        ),
        Prospect(
            id=new_id(),
            company_id=ids["companies"][2],
            first_name="Martin",
            last_name="Černý",
            email="martin.cerny@initech.example.test",
            email_verified=False,
            email_status="risky",
            title="Majitel",
            seniority="c_suite",
            department="vlastník",
            source="manual",
            status="new",
            score=40,
        ),
    ]
    for p in prospects:
        pid = await state.add_prospect(p)
        ids["prospects"].append(pid)

    # ── 3. Settings ──
    settings_data = [
        ("operator_center.pause_all", "0"),
        ("operator_center.reply_mode", "manual_review"),
        ("operator_center.automation_allowed", "1"),
        ("email.daily_limit", "50"),
        ("email.hourly_limit", "10"),
    ]
    for key, value in settings_data:
        await state.set_setting(key, value)
        ids["settings"].append(key)

    # ── 4. Send policy ──
    async with state._connect() as db:
        await db.execute(
            """INSERT OR IGNORE INTO send_policy (id) VALUES (1)"""
        )
        await db.execute(
            """UPDATE send_policy
               SET sending_enabled=1, pause_all=0, manual_approval_required=1,
                   updated_at=?, updated_by='operator'
               WHERE id=1""",
            (now.isoformat(),),
        )
        await db.commit()
        ids["send_policy"].append("send_policy_1")

    # ── 5. AI budget config ──
    async with state._connect() as db:
        await db.execute(
            """INSERT INTO ai_budget_config
               (key, value_json, updated_at)
               VALUES (?, ?, ?)""",
            (
                "budget_acme",
                json.dumps({"daily_budget_usd": 10.0, "monthly_budget_usd": 100.0,
                           "max_cost_per_job_usd": 1.0, "max_output_tokens": 4096}),
                now.isoformat(),
            ),
        )
        await db.commit()
        ids["ai_budget_config"].append("budget_acme")

    # ── 6. AI cost control state ──
    async with state._connect() as db:
        await db.execute(
            """INSERT INTO ai_cost_control_state
               (key, value_json, updated_at)
               VALUES (?, ?, ?)""",
            (
                "budget_state_acme",
                json.dumps({"state": "active", "active": True,
                           "reserved_today_usd": 0.50, "reserved_month_usd": 5.00}),
                now.isoformat(),
            ),
        )
        await db.commit()

    # ── 7. Conversations ──
    conversations = []
    for i, pid in enumerate(ids["prospects"][:2]):
        cid = new_id()
        convo = Conversation(
            id=cid,
            prospect_id=pid,
            channel="email",
            thread=[
                Message(
                    sender="sellbird",
                    content="Dobrý den, chtěli byste si prohlédnout naši nabídku?",
                    timestamp=utcnow(),
                ),
                Message(
                    sender="prospect",
                    content="Dobrý den, ano, zajímá mě vaše nabídka.",
                    timestamp=utcnow(),
                ),
            ],
            intent="interested",
            stage="engaged",
            status="replied",
        )
        await state.add_conversation(convo)
        ids["conversations"].append(cid)
        conversations.append(convo)

    # ── 8. Outbox items ──
    for i, pid in enumerate(ids["prospects"][:2]):
        oid = await state.add_outbox_item(
            prospect_id=pid,
            to_email=ids["prospects"][i] and (
                "jan.novak@acme.example.test" if i == 0 else "petra.dvorakova@globex.example.test"
            ),
            subject="Nabídka spolupráce",
            body="Dobrý den, nabízíme naše služby.",
            send_at=now.isoformat(),
            status="sent" if i == 0 else "pending_review",
            kind="sequence",
            step=1,
            approved_by="operator" if i == 0 else "",
            thread_ref="",
            in_reply_to="",
        )
        if oid:
            ids["outbox"].append(oid)

    # ── 9. Inbox messages ──
    async with state._connect() as db:
        for i, (pid, email_addr) in enumerate(zip(
            ids["prospects"][:2],
            ["jan.novak@acme.example.test", "petra.dvorakova@globex.example.test"],
        )):
            mid = new_id()
            await db.execute(
                """INSERT INTO inbox_messages
                   (id, mailbox_id, provider_id, from_email, to_email, subject,
                    body, message_id, in_reply_to, thread_ref, received_at,
                    is_bounce, headers_json, prospect_id, conversation_id,
                    folder, uidvalidity, uid, category, analysis_json)
                   VALUES (?, '', ?, ?, ?, ?, ?, ?, '', '', ?, 0, '{}', ?, ?,
                    'inbox', 1, ?, 'unknown', '{}')""",
                (
                    mid,                          # id
                    email_addr,                   # provider_id
                    "matyas@recepce.tech",        # from_email
                    email_addr,                   # to_email
                    "Re: Nabídka spolupráce",     # subject
                    "Děkuji za nabídku, rád bych se dozvěděl více.",  # body
                    f"<{mid}@example.test>",      # message_id
                    now.isoformat(),              # received_at
                    pid,                          # prospect_id
                    conversations[i].id if i < len(conversations) else "",  # conversation_id
                    i + 1,                        # uid
                ),
            )
            ids["inbox_messages"].append(mid)
        await db.commit()

    # ── 10. Knowledge entries ──
    knowledge_entries = [
        ("Co děláme", "company", "Jsme digitální agentura zaměřená na vývoj webů a AI recepce."),
        ("Ceny webů", "pricing", "Vývoj webu od 25 000 Kč."),
        ("Eskalace", "policy", "Citlivé dotazy předáváme lidskému operátorovi."),
    ]
    for title, category, content in knowledge_entries:
        kid = new_id()
        await state.stage_knowledge_entry(
            entry_id=kid,
            title=title,
            category=category,
            content=content,
            source_ref="manual",
            source_path="manual",
            source_section="main",
            source_sha256=hashlib.sha256(content.encode()).hexdigest(),
            ingested_at=now.isoformat(),
        )
        await state.review_knowledge_entry(
            kid, "approved",
            verification_status="operator_verified",
            reviewed_by="operator",
            note="Test data",
        )
        ids["knowledge_entries"].append(kid)

    # ── 11. Company profiles ──
    async with state._connect() as db:
        for cid in ids["companies"][:2]:
            await db.execute(
                """INSERT INTO company_profiles
                   (company_id, current_version, updated_at)
                    VALUES (?, 0, ?)""",
                (cid, now.isoformat()),
            )
        await db.commit()
        ids["company_profiles"].append("company_profiles_2")

    # ── 12. Audit log ──
    async with state._connect() as db:
        await db.execute(
            """INSERT INTO audit_log
               (id, actor_id, action, entity_type, entity_id,
                details_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                new_id(), "operator", "knowledge_approved", "knowledge_entry",
                ids["knowledge_entries"][0],
                json.dumps({"entry_id": ids["knowledge_entries"][0]}),
                now.isoformat(),
            ),
        )
        await db.commit()
        ids["audit_log"].append("audit_1")

    # ── 13. IMAP sync state ──
    async with state._connect() as db:
        await db.execute(
            """INSERT INTO imap_sync_state
               (mailbox_id, folder, uidvalidity, last_uid, sync_state, updated_at)
                VALUES (?, 'inbox', '1', 100, 'ready', ?)""",
            ("main", now.isoformat()),
        )
        await db.commit()
        ids["imap_sync_state"].append("imap_sync_1")

    return ids


# ── Backup / Restore / Verify ───────────────────────────────────────────

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def file_size(path: Path) -> int:
    return path.stat().st_size


def run_command(cmd: list[str]) -> tuple[int, str, str]:
    """Run a command, return (returncode, stdout, stderr)."""
    import subprocess
    p = __import__("subprocess").run(
        cmd, capture_output=True, text=True, timeout=60
    )
    return p.returncode, p.stdout, p.stderr


def sqlite_integrity_check(db_path: Path) -> tuple[bool, str]:
    """Run PRAGMA integrity_check and quick_check."""
    con = sqlite3.connect(str(db_path))
    cur = con.cursor()
    try:
        cur.execute("PRAGMA integrity_check")
        integrity = cur.fetchone()[0]
        cur.execute("PRAGMA quick_check")
        quick = cur.fetchone()[0]
        ok = integrity == "ok" and quick == "ok"
        return ok, f"integrity={integrity}, quick={quick}"
    finally:
        con.close()


def sqlite_count_all(db_path: Path) -> dict[str, int]:
    """Count rows in all tables."""
    con = sqlite3.connect(str(db_path))
    cur = con.cursor()
    counts: dict[str, int] = {}
    try:
        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        for (table,) in cur.fetchall():
            if table == "sqlite_sequence":
                continue
            try:
                cur.execute(f"SELECT COUNT(*) FROM {table}")
                counts[table] = cur.fetchone()[0]
            except Exception:
                counts[table] = -1
    finally:
        con.close()
    return counts


def sqlite_user_version(db_path: Path) -> int:
    con = sqlite3.connect(str(db_path))
    cur = con.cursor()
    cur.execute("PRAGMA user_version")
    v = cur.fetchone()[0]
    con.close()
    return v


def sqlite_tables_and_indexes(db_path: Path) -> tuple[list[str], list[str]]:
    con = sqlite3.connect(str(db_path))
    cur = con.cursor()
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    tables = [r[0] for r in cur.fetchall()]
    cur.execute("SELECT name FROM sqlite_master WHERE type='index' ORDER BY name")
    indexes = [r[0] for r in cur.fetchall()]
    con.close()
    return tables, indexes


# ── Main rehearsal ──────────────────────────────────────────────────────

async def main() -> None:
    parser = argparse.ArgumentParser(description="R FLOW DB backup/restore rehearsal")
    parser.add_argument(
        "--test-dir", default="/tmp/rflow-db-rehearsal",
        help="Directory for isolated test databases",
    )
    args = parser.parse_args()

    test_dir = Path(args.test_dir)
    if test_dir.exists():
        shutil.rmtree(test_dir)
    test_dir.mkdir(parents=True, exist_ok=True)

    source_db = test_dir / "source.db"
    backup_file = test_dir / "sellbird.backup.db"
    restored_db = test_dir / "restored.db"

    print("=" * 70)
    print("R FLOW — Database Backup & Restore Rehearsal")
    print("=" * 70)
    print(f"Test directory: {test_dir}")
    print()

    # ── Step 1: Create isolated database with synthetic data ──
    print("[1/7] Creating isolated test database with synthetic data...")
    t0 = time.time()
    state = StateManager(str(source_db))
    await state.init_db()
    ids = await seed_synthetic_data(state)
    t1 = time.time()
    print(f"  Created in {t1 - t0:.2f}s")
    print(f"  Companies: {len(ids['companies'])}, Prospects: {len(ids['prospects'])}")
    print(f"  Conversations: {len(ids['conversations'])}, Outbox: {len(ids['outbox'])}")
    print(f"  Inbox messages: {len(ids['inbox_messages'])}, Knowledge: {len(ids['knowledge_entries'])}")
    print(f"  Settings: {len(ids['settings'])}, Audit log: {len(ids['audit_log'])}")
    source_version = sqlite_user_version(source_db)
    print(f"  Schema version: {source_version}")
    print()

    # Record source checksums before backup
    source_hash = sha256_file(source_db)
    source_size = file_size(source_db)
    source_counts = sqlite_count_all(source_db)
    print(f"  Source DB size: {source_size} bytes, SHA256: {source_hash[:16]}...")
    print()

    # ── Step 2: Perform backup ──
    print("[2/7] Performing database backup (file copy)...")
    t0 = time.time()
    shutil.copy2(str(source_db), str(backup_file))
    t1 = time.time()
    backup_size = file_size(backup_file)
    backup_hash = sha256_file(backup_file)
    print(f"  Backup created in {t1 - t0:.2f}s")
    print(f"  Backup file: {backup_file}")
    print(f"  Backup size: {backup_size} bytes, SHA256: {backup_hash[:16]}...")
    print(f"  Hash matches source: {backup_hash == source_hash}")
    print()

    # ── Step 3: Verify backup integrity ──
    print("[3/7] Verifying backup integrity...")
    ok, detail = sqlite_integrity_check(backup_file)
    print(f"  Integrity check: {'PASS' if ok else 'FAIL'} ({detail})")
    backup_counts = sqlite_count_all(backup_file)
    backup_version = sqlite_user_version(backup_file)
    print(f"  Schema version: {backup_version}")
    tables_b, indexes_b = sqlite_tables_and_indexes(backup_file)
    print(f"  Tables: {len(tables_b)}, Indexes: {len(indexes_b)}")
    print()

    # ── Step 4: Restore into separate database ──
    print("[4/7] Restoring backup into separate database...")
    t0 = time.time()
    shutil.copy2(str(backup_file), str(restored_db))
    t1 = time.time()
    print(f"  Restored in {t1 - t0:.2f}s")
    print(f"  Restored DB: {restored_db}")
    print()

    # ── Step 5: Verify restored data ──
    print("[5/7] Verifying restored data...")
    restored_ok = True

    # Schema version
    restored_version = sqlite_user_version(restored_db)
    if restored_version != source_version:
        print(f"  FAIL: Schema version mismatch: {restored_version} != {source_version}")
        restored_ok = False
    else:
        print(f"  PASS: Schema version = {restored_version}")

    # Integrity check
    ok, detail = sqlite_integrity_check(restored_db)
    if not ok:
        print(f"  FAIL: Integrity check failed ({detail})")
        restored_ok = False
    else:
        print(f"  PASS: Integrity check ({detail})")

    # Row counts
    restored_counts = sqlite_count_all(restored_db)
    count_mismatch = False
    for table in ["companies", "prospects", "conversations", "outbox",
                  "inbox_messages", "knowledge_entries", "settings",
                  "audit_log", "company_profiles", "send_policy",
                  "ai_budget_config", "imap_sync_state"]:
        src = source_counts.get(table, -1)
        rst = restored_counts.get(table, -1)
        if src != rst:
            print(f"  FAIL: Row count mismatch in {table}: source={src}, restored={rst}")
            count_mismatch = True
    if not count_mismatch:
        print(f"  PASS: All row counts match ({len(source_counts)} tables)")

    # Tables and indexes match
    tables_r, indexes_r = sqlite_tables_and_indexes(restored_db)
    if set(tables_b) != set(tables_r):
        print(f"  FAIL: Table mismatch: backup={set(tables_b)}, restored={set(tables_r)}")
        restored_ok = False
    else:
        print(f"  PASS: All {len(tables_r)} tables present in restored DB")

    # Verify specific data via StateManager
    print()
    print("  Verifying data via StateManager models...")
    restored_state = StateManager(str(restored_db))
    await restored_state.init_db()

    # Check companies
    async with restored_state._connect() as db:
        async with db.execute("SELECT COUNT(*) FROM companies") as cur:
            comp_count = (await cur.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM prospects") as cur:
            prosp_count = (await cur.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM conversations") as cur:
            conv_count = (await cur.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM knowledge_entries WHERE approved=1") as cur:
            kb_count = (await cur.fetchone())[0]
        async with db.execute("SELECT value FROM settings WHERE key='operator_center.pause_all'") as cur:
            row = await cur.fetchone()
            pause_all = row[0] if row else "MISSING"
    print(f"    Companies: {comp_count} (expected {len(ids['companies'])})")
    print(f"    Prospects: {prosp_count} (expected {len(ids['prospects'])})")
    print(f"    Conversations: {conv_count} (expected {len(ids['conversations'])})")
    print(f"  Approved knowledge: {kb_count} (expected {len(ids['knowledge_entries'])})")
    print(f"    Pause All setting: {pause_all} (expected 0)")

    if comp_count == len(ids["companies"]) and prosp_count == len(ids["prospects"]):
        print("  PASS: Key entity counts match")
    else:
        print("  FAIL: Key entity counts mismatch")
        restored_ok = False

    # ── Step 6: Error scenario — corrupted backup ──
    print()
    print("[6/7] Testing error scenario — corrupted backup...")
    corrupted_db = test_dir / "corrupted.db"
    shutil.copy2(str(backup_file), str(corrupted_db))
    # Corrupt it by flipping bytes in the middle
    with open(corrupted_db, "r+b") as f:
        f.seek(4096)
        f.write(b"\x00\x01\x02\x03\x04\x05")
    ok_corrupt, detail_corrupt = sqlite_integrity_check(corrupted_db)
    print(f"  Corrupted DB integrity check: {'PASS (unexpected)' if ok_corrupt else 'PASS (expected fail)'} ({detail_corrupt})")
    if ok_corrupt:
        print("  WARNING: Corrupted database passed integrity check — SQLite may have auto-recovered")
    else:
        print("  PASS: Corrupted backup correctly detected as invalid")

    # ── Step 7: Failed restore does not damage source ──
    print()
    print("[7/7] Verifying source database untouched after restore attempts...")
    source_hash_after = sha256_file(source_db)
    if source_hash == source_hash_after:
        print("  PASS: Source database hash unchanged")
    else:
        print("  FAIL: Source database was modified!")
        restored_ok = False

    # ── Summary ──
    print()
    print("=" * 70)
    print("REHEARSAL SUMMARY")
    print("=" * 70)
    print(f"  Source DB:           {source_db}")
    print(f"  Backup file:         {backup_file}")
    print(f"  Restored DB:         {restored_db}")
    print(f"  Source size:         {source_size} bytes")
    print(f"  Backup size:         {backup_size} bytes")
    print(f"  Schema version:      {source_version}")
    print(f"  Tables:              {len(tables_b)}")
    print(f"  Indexes:             {len(indexes_b)}")
    print(f"  Backup integrity:    {'PASS' if ok else 'FAIL'}")
    print(f"  Restore integrity:   {'PASS' if restored_ok else 'FAIL'}")
    print(f"  Source untouched:    {'PASS' if source_hash == source_hash_after else 'FAIL'}")
    print(f"  Corrupt detection:   {'PASS' if not ok_corrupt else 'WARN'}")
    overall = "PASS" if (ok and restored_ok and source_hash == source_hash_after) else "FAIL"
    print(f"  OVERALL:             {overall}")
    print("=" * 70)

    return 0 if overall == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
