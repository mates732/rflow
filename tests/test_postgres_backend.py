import pytest

from sellbird import storage
from sellbird.postgres_backend import _HybridRow, rewrite_sql
from sellbird.postgres_schema import compile_postgres_baseline


def test_database_locator_keeps_sqlite_for_local_development(monkeypatch, tmp_path):
    monkeypatch.delenv("SELLBIRD_DATABASE_URL", raising=False)
    monkeypatch.delenv("SELLBIRD_ENV", raising=False)

    assert storage.database_locator(tmp_path / "state.db") == str(tmp_path / "state.db")


def test_production_database_locator_refuses_sqlite_fallback(monkeypatch, tmp_path):
    monkeypatch.delenv("SELLBIRD_DATABASE_URL", raising=False)
    monkeypatch.setenv("SELLBIRD_ENV", "production")

    with pytest.raises(RuntimeError, match="refusing local SQLite"):
        storage.database_locator(tmp_path / "state.db")


def test_production_database_locator_requires_verified_tls(monkeypatch):
    monkeypatch.setenv("SELLBIRD_ENV", "production")
    monkeypatch.setenv(
        "SELLBIRD_DATABASE_URL",
        "postgresql://app:secret@db.example.test:5432/postgres?sslmode=require",
    )

    with pytest.raises(ValueError, match="sslmode=verify-full"):
        storage.database_locator("unused.db")


def test_production_database_locator_selects_postgres_without_exposing_dsn(monkeypatch):
    dsn = "postgresql://app:secret@db.example.test:5432/postgres?sslmode=verify-full"
    monkeypatch.setenv("SELLBIRD_ENV", "production")
    monkeypatch.setenv("SELLBIRD_DATABASE_URL", dsn)

    assert storage.database_locator("unused.db") == f"pg:{dsn}"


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
