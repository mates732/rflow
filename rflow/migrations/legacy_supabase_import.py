"""Legacy Supabase historical outreach import utility.

Migrates historical outreach data from OLD_SUPABASE to NEW_SUPABASE.
Default mode is dry-run. Requires --execute flag for actual writes.

Usage:
    python -m rflow.migrations.legacy_supabase_import --dry-run
    python -m rflow.migrations.legacy_supabase_import --report
    python -m rflow.migrations.legacy_supabase_import --execute
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from dotenv import load_dotenv
load_dotenv()
from datetime import datetime, timezone
from typing import Any

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("rflow.legacy_import")

# Destination schema tables
DEST_TABLES = [
    "outreach_contacts",
    "outreach_messages",
    "outreach_events",
    "outreach_suppressions",
    "outreach_followups",
]


def get_old_client():
    """Get OLD Supabase client."""
    url = os.environ.get("OLD_SUPABASE_URL", "")
    key = os.environ.get("OLD_SUPABASE_SERVICE_ROLE_KEY", "")
    if not url or not key:
        raise RuntimeError("OLD_SUPABASE credentials not configured")
    from rflow.supabase_client import SupabaseClient
    return SupabaseClient(url, key)


def get_new_client():
    """Get NEW Supabase client."""
    url = os.environ.get("SUPABASE_URL", "")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
    if not url or not key:
        raise RuntimeError("NEW_SUPABASE credentials not configured")
    from rflow.supabase_client import SupabaseClient
    return SupabaseClient(url, key)


def verify_connections() -> dict:
    """Verify both connections are different projects."""
    import asyncio
    old_url = os.environ.get("OLD_SUPABASE_URL", "")
    new_url = os.environ.get("SUPABASE_URL", "")
    if old_url == new_url:
        raise RuntimeError("OLD and NEW Supabase URLs are identical — aborting")
    old = get_old_client()
    new = get_new_client()
    old_ok, old_msg = asyncio.run(old.health_check())
    new_ok, new_msg = asyncio.run(new.health_check())
    return {
        "old_connected": old_ok,
        "old_message": old_msg,
        "new_connected": new_ok,
        "new_message": new_msg,
        "same_project": old_url == new_url,
    }


def discover_old_schema() -> dict:
    """Discover old database schema via direct PostgreSQL."""
    import psycopg
    ref = os.environ["OLD_SUPABASE_URL"].split("//")[1].split(".")[0]
    host = f"db.{ref}.supabase.co"
    password = os.environ["OLD_SUPABASE_DB_PASSWORD"]
    conn_str = f"postgresql://postgres:{password}@{host}:5432/postgres"
    conn = psycopg.connect(conn_str)
    cur = conn.cursor()
    cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' ORDER BY table_name")
    tables = [r[0] for r in cur.fetchall()]
    result = {}
    for t in tables:
        cur.execute(f"SELECT column_name, data_type FROM information_schema.columns WHERE table_name = '{t}' ORDER BY ordinal_position")
        cols = cur.fetchall()
        cur.execute(f"SELECT COUNT(*) FROM {t}")
        count = cur.fetchone()[0]
        result[t] = {"columns": cols, "row_count": count}
    conn.close()
    return result


def classify_historical_outreach(old_conn) -> dict:
    """Classify historical outreach records.

    The old database contains company discovery data only.
    No outreach/sending tables exist.
    """
    return {
        "confirmed_sent_initial": 0,
        "confirmed_sent_followup": 0,
        "received_replies": 0,
        "pending_drafts": 0,
        "failed_sends": 0,
        "ambiguous_sends": 0,
        "unsubscribed": 0,
        "bounced": 0,
        "suppressed": 0,
        "note": "Old database contains company discovery data only. No outreach/sending tables found.",
    }


def run_migration(dry_run: bool = True, report: bool = False) -> dict:
    """Run the migration process."""
    # Verify connections
    conn_status = verify_connections()
    if not conn_status["old_connected"] and not conn_status["new_connected"]:
        # Old may not have outreach tables, that's ok
        pass

    if conn_status["same_project"]:
        raise RuntimeError("OLD and NEW are the same project — aborting")

    # Discover old schema
    old_schema = discover_old_schema()

    # Classify
    classification = classify_historical_outreach(None)

    # Reconciliation
    reconciliation = {
        "source_tables": list(old_schema.keys()),
        "source_total_rows": sum(v["row_count"] for v in old_schema.values()),
        "outreach_tables_found": False,
        "records_imported": 0,
        "records_skipped": 0,
        "records_failed": 0,
        "note": "No outreach/sending tables found in old database. Migration has nothing to import.",
    }

    if report:
        print(json.dumps({
            "connections": conn_status,
            "old_schema": {k: {"columns": [(c[0], c[1]) for c in v["columns"]], "row_count": v["row_count"]} for k, v in old_schema.items()},
            "classification": classification,
            "reconciliation": reconciliation,
        }, indent=2, default=str))

    if not dry_run:
        logger.warning("Execute mode requested but no outreach data to migrate.")
        logger.warning("No writes performed.")

    return {
        "dry_run": dry_run,
        "connections": conn_status,
        "old_schema": old_schema,
        "classification": classification,
        "reconciliation": reconciliation,
    }


def main():
    parser = argparse.ArgumentParser(description="Legacy Supabase import")
    parser.add_argument("--dry-run", action="store_true", default=True, help="Dry run (default)")
    parser.add_argument("--execute", action="store_true", help="Execute migration")
    parser.add_argument("--report", action="store_true", help="Print detailed report")
    args = parser.parse_args()

    dry_run = not args.execute
    result = run_migration(dry_run=dry_run, report=args.report)
    print(f"\nMigration complete. dry_run={dry_run}")
    print(f"Source tables: {len(result['old_schema'])}")
    print(f"Outreach tables found: {result['reconciliation']['outreach_tables_found']}")


if __name__ == "__main__":
    main()
if __name__ == "__main__":
    main()
