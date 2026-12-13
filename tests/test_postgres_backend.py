import sqlite3
import re

import pytest

from rflow import storage
from rflow.postgres_backend import _HybridRow, rewrite_sql
from rflow.outreach_ledger import (
    _CLAIM_FOLLOWUP_SQL,
    _FINALIZE_FOLLOWUP_SQL,
    _GET_DUE_FOLLOWUPS_SQL,
    _RECLAIM_EXPIRED_CLAIM_SQL,
    _REJECT_FOLLOWUP_SQL,
    _RENEW_FOLLOWUP_CLAIM_SQL,
)
from rflow.postgres_schema import (
    compile_postgres_baseline,
    compile_postgres_v43_to_v44,
)


def test_database_locator_keeps_sqlite_for_local_development(monkeypatch, tmp_path):
    monkeypatch.delenv("RFLOW_DATABASE_URL", raising=False)
    monkeypatch.delenv("RFLOW_ENV", raising=False)

    assert storage.database_locator(tmp_path / "state.db") == str(tmp_path / "state.db")


def test_production_database_locator_refuses_sqlite_fallback(monkeypatch, tmp_path):
    monkeypatch.delenv("RFLOW_DATABASE_URL", raising=False)
    monkeypatch.delenv("RFLOW_SQLITE_PATH", raising=False)
    monkeypatch.setenv("RFLOW_ENV", "production")

    with pytest.raises(RuntimeError, match="refusing local SQLite"):
        storage.database_locator(tmp_path / "state.db")


def test_production_database_locator_requires_explicit_existing_sqlite_path(
    monkeypatch, tmp_path,
):
    database = tmp_path / "data" / "rflow.db"
    database.parent.mkdir()
    sqlite3.connect(database).close()
    monkeypatch.setenv("RFLOW_ENV", "production")
    monkeypatch.setenv("RFLOW_HOME", str(tmp_path))
    monkeypatch.delenv("RFLOW_DATABASE_URL", raising=False)
    monkeypatch.setenv("RFLOW_SQLITE_PATH", str(database))

    assert storage.database_locator(database) == str(database)


def test_production_database_locator_rejects_sqlite_fallbacks_and_conflicts(
    monkeypatch, tmp_path,
):
    database = tmp_path / "data" / "rflow.db"
    database.parent.mkdir()
    sqlite3.connect(database).close()
    monkeypatch.setenv("RFLOW_ENV", "production")
    monkeypatch.setenv("RFLOW_HOME", str(tmp_path))
    monkeypatch.delenv("RFLOW_DATABASE_URL", raising=False)
    monkeypatch.setenv("RFLOW_SQLITE_PATH", str(tmp_path / "other.db"))

    with pytest.raises(ValueError, match="RFLOW_HOME/data/rflow.db"):
        storage.database_locator(database)

    monkeypatch.setenv("RFLOW_SQLITE_PATH", str(database))
    monkeypatch.setenv(
        "RFLOW_DATABASE_URL",
        "postgresql://app@db.example.test/rflow?sslmode=verify-full",
    )
    with pytest.raises(ValueError, match="exactly one"):
        storage.database_locator(database)


def test_production_database_locator_requires_verified_tls(monkeypatch):
    monkeypatch.setenv("RFLOW_ENV", "production")
    monkeypatch.delenv("RFLOW_SQLITE_PATH", raising=False)
    monkeypatch.setenv(
        "RFLOW_DATABASE_URL",
        "postgresql://app:secret@db.example.test:5432/postgres?sslmode=require",
    )

    with pytest.raises(ValueError, match="sslmode=verify-full"):
        storage.database_locator("unused.db")


def test_production_database_locator_selects_postgres_without_exposing_dsn(monkeypatch):
    dsn = "postgresql://app:secret@db.example.test:5432/postgres?sslmode=verify-full"
    monkeypatch.setenv("RFLOW_ENV", "production")
    monkeypatch.delenv("RFLOW_SQLITE_PATH", raising=False)
    monkeypatch.setenv("RFLOW_DATABASE_URL", dsn)

    assert storage.database_locator("unused.db") == f"pg:{dsn}"


def test_production_state_manager_accepts_explicit_configured_sqlite_path(
    monkeypatch, tmp_path,
):
    database = tmp_path / "data" / "rflow.db"
    database.parent.mkdir()
    sqlite3.connect(database).close()
    monkeypatch.setenv("RFLOW_ENV", "production")
    monkeypatch.setenv("RFLOW_HOME", str(tmp_path))
    monkeypatch.setenv("RFLOW_SQLITE_PATH", str(database))
    monkeypatch.delenv("RFLOW_DATABASE_URL", raising=False)
    monkeypatch.delenv("RFLOW_DB_PATH", raising=False)

    from rflow.state import StateManager

    state = StateManager(db_path=str(database), environment="production")

    assert state.db_path == str(database)


def test_production_state_manager_rejects_unconfigured_sqlite_path(
    monkeypatch, tmp_path,
):
    database = tmp_path / "rflow.db"
    monkeypatch.setenv("RFLOW_ENV", "production")
    monkeypatch.delenv("RFLOW_SQLITE_PATH", raising=False)
    monkeypatch.delenv("RFLOW_DATABASE_URL", raising=False)

    from rflow.state import StateManager

    with pytest.raises(RuntimeError, match="explicit RFLOW_SQLITE_PATH"):
        StateManager(db_path=str(database), environment="production")


def test_production_state_manager_rejects_different_sqlite_path(
    monkeypatch, tmp_path,
):
    database = tmp_path / "data" / "rflow.db"
    other_database = tmp_path / "data" / "other.db"
    database.parent.mkdir()
    sqlite3.connect(database).close()
    sqlite3.connect(other_database).close()
    monkeypatch.setenv("RFLOW_ENV", "production")
    monkeypatch.setenv("RFLOW_HOME", str(tmp_path))
    monkeypatch.setenv("RFLOW_SQLITE_PATH", str(database))
    monkeypatch.delenv("RFLOW_DATABASE_URL", raising=False)
    monkeypatch.delenv("RFLOW_DB_PATH", raising=False)

    from rflow.state import StateManager

    with pytest.raises(ValueError, match="RFLOW_HOME/data/rflow.db"):
        StateManager(db_path=str(other_database), environment="production")


def test_postgres_sql_rewrites_qmarks_rowid_and_ignore_conflicts():
    sql = "INSERT OR IGNORE INTO events(id, details) VALUES (?, '?') -- ?\n"

    assert rewrite_sql(sql) == (
        "INSERT INTO events(id, details) VALUES (%s, '?') ON CONFLICT DO NOTHING"
    )
    assert rewrite_sql("SELECT rowid FROM events WHERE id=?") == (
        "SELECT rflow_rowid FROM events WHERE id=%s"
    )


def test_postgres_sql_rewrites_transaction_and_json_table_functions():
    assert rewrite_sql("BEGIN IMMEDIATE") == "BEGIN"
    assert rewrite_sql(
        "SELECT 1 FROM campaigns c, json_each(c.prospect_ids_json) p "
        "WHERE p.value=?"
    ) == (
        "SELECT 1 FROM campaigns c, "
        "jsonb_array_elements_text(c.prospect_ids_json::jsonb) AS p(value) "
        "WHERE p.value=%s"
    )
    assert rewrite_sql("SELECT datetime('now', 'start of month')") == (
        "SELECT to_char(date_trunc('month', CURRENT_TIMESTAMP) AT TIME ZONE 'UTC', "
        "'YYYY-MM-DD HH24:MI:SS')"
    )
    assert rewrite_sql("SELECT instr(p.email, '@') > 0") == (
        "SELECT strpos(p.email, '@') > 0"
    )


def test_postgres_authorization_expiry_compares_normalized_utc_text():
    assert rewrite_sql(
        "SELECT 1 WHERE datetime(a.expires_at)>datetime('now')"
    ) == (
        "SELECT 1 WHERE datetime(a.expires_at) > "
        "to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')"
    )


@pytest.mark.parametrize(
    ("query", "parameter_count", "required_sql"),
    [
        (
            _GET_DUE_FOLLOWUPS_SQL,
            2,
            (
                "f.due_at <= (%s::timestamptz AT TIME ZONE 'UTC')",
                "EXTRACT(EPOCH FROM ((f.claim_expires_at) AT TIME ZONE 'UTC')) "
                "<= (EXTRACT(EPOCH FROM %s::timestamptz))",
            ),
        ),
        (
            _CLAIM_FOLLOWUP_SQL,
            3,
            (
                "claimed_at=date_trunc('milliseconds', timezone('UTC', now()))",
                "now() + (%s)::interval",
            ),
        ),
        (
            _RECLAIM_EXPIRED_CLAIM_SQL,
            3,
            (
                "now() + (%s)::interval",
                "EXTRACT(EPOCH FROM ((claim_expires_at) AT TIME ZONE 'UTC')) "
                "<= EXTRACT(EPOCH FROM now())",
            ),
        ),
        (
            _RENEW_FOLLOWUP_CLAIM_SQL,
            5,
            (
                "LEAST(now() + (%s)::interval, "
                "(claimed_at AT TIME ZONE 'UTC') + (%s)::interval)",
                "claimed_by=%s",
                "EXTRACT(EPOCH FROM ((claim_expires_at) AT TIME ZONE 'UTC')) "
                "> EXTRACT(EPOCH FROM now())",
                "AND EXTRACT(EPOCH FROM ((claimed_at AT TIME ZONE 'UTC') + "
                "(%s)::interval)) > EXTRACT(EPOCH FROM now())",
            ),
        ),
        (
            _FINALIZE_FOLLOWUP_SQL,
            3,
            (
                "status='processed'",
                "claimed_by=%s",
                "EXTRACT(EPOCH FROM ((claim_expires_at) AT TIME ZONE 'UTC')) "
                "> EXTRACT(EPOCH FROM now())",
            ),
        ),
        (
            _REJECT_FOLLOWUP_SQL,
            3,
            (
                "status='rejected'",
                "claimed_by=%s",
                "EXTRACT(EPOCH FROM ((claim_expires_at) AT TIME ZONE 'UTC')) "
                "> EXTRACT(EPOCH FROM now())",
            ),
        ),
    ],
    ids=("get-due", "claim", "reclaim", "renew", "finalize", "reject"),
)
def test_postgres_rewrites_every_outreach_lease_query(
    query, parameter_count, required_sql,
):
    translated = rewrite_sql(query)

    assert translated.count("%s") == parameter_count
    assert all(fragment in translated for fragment in required_sql)
    assert not re.search(r"\b(?:strftime|julianday|min)\s*\(", translated, re.IGNORECASE)


def test_postgres_sql_rejects_untranslated_sqlite_specific_statements():
    with pytest.raises(ValueError, match="PRAGMA"):
        rewrite_sql("PRAGMA user_version")
    with pytest.raises(ValueError, match="explicit ON CONFLICT"):
        rewrite_sql("INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)")


def test_hybrid_postgres_row_supports_mapping_and_sqlite_style_indexing():
    row = _HybridRow(("id", "status"), ("id-1", "pending"))

    assert row["id"] == row[0] == "id-1"
    assert row["status"] == row[1] == "pending"
    assert tuple(row) == ("id-1", "pending")
    assert dict(row) == {"id": "id-1", "status": "pending"}


def test_postgres_baseline_is_transactional_and_requires_history_import():
    baseline = compile_postgres_baseline()

    assert baseline.sql.startswith("BEGIN;")
    assert baseline.sql.rstrip().endswith("COMMIT;")
    assert (
        f"historical_imported) VALUES (TRUE, {baseline.source_version}, FALSE);"
        in baseline.sql
    )


def test_incremental_upgrade_preflights_versioned_baseline_objects():
    upgrade = compile_postgres_v43_to_v44().sql

    preflight = upgrade.index("R FLOW v43 baseline incomplete")
    delta = upgrade.index("ALTER TABLE rflow.knowledge_entries")
    assert preflight < delta
    assert "information_schema.columns" in upgrade
    assert "outbox_revisions" in upgrade
    assert "test_deliveries" in upgrade
    assert "autonomous_audit" in upgrade
    assert "idx_autonomous_audit_environment" in upgrade
    assert "pg_constraint" in upgrade
    assert "ck_contacts_verification_state" in upgrade
