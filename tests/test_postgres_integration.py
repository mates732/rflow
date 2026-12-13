"""Disposable local PostgreSQL rehearsal for the v30-to-v53 migrations."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.rows import dict_row

from rflow import storage
from rflow.legacy_import import LegacyImportConflict, import_legacy_history
from rflow.models.company import Company
from rflow.models.conversation import Conversation
from rflow.models.prospect import Prospect
from rflow.outreach import Authorization
from rflow.outreach_ledger import OUTREACH_LEDGER_SCHEMA_SQL
from rflow.postgres_backend import PostgresBackend, PostgresSchemaError
from rflow.postgres_migrations import (
    apply_postgres_migration,
    build_baseline_migration,
    build_incremental_migration,
)
from rflow.state import StateManager
from rflow.postgres_schema import SCHEMA_VERSION
from rflow.storage import split
from tests.test_legacy_import import synthetic_legacy_rows

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_ISOLATED_POSTGRES") != "1",
    reason="set RUN_ISOLATED_POSTGRES=1 to run the disposable PostgreSQL rehearsal",
)


def _run(*args: str, env: dict | None = None) -> str:
    completed = subprocess.run(
        args, check=True, capture_output=True, text=True, env=env,
    )
    return completed.stdout


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _psql(
    port: int, sql: str | None = None, file: str | None = None,
    database: str = "postgres",
) -> str:
    command = [
        shutil.which("psql") or "psql",
        "-h", "127.0.0.1", "-p", str(port),
        "-U", "postgres", "-d", database, "-v", "ON_ERROR_STOP=1",
    ]
    if file:
        command.extend(["-f", file])
    else:
        command.extend(["-c", sql or ""])
    return _run(*command)


def _backup_restore_rehearsal(port: int, tmp_path):
    service_file = tmp_path / "pg_service.conf"
    service_file.write_text(
        f"[rflow-test]\nhost=127.0.0.1\nport={port}\ndbname=postgres\nuser=postgres\n"
    )
    backup_dir = tmp_path / "backups"
    env = os.environ.copy()
    env.update({
        "PGSERVICE": "rflow-test",
        "PGSERVICEFILE": str(service_file),
        "BACKUP_DIR": str(backup_dir),
    })
    _run("bash", "ops/postgres/backup.sh", env=env)
    [dump] = backup_dir.glob("rflow-*.dump")
    assert dump.stat().st_size > 0

    restore_database = "rflow_restore_test"
    _psql(port, f"CREATE DATABASE {restore_database}")
    restore_dsn = f"postgresql://rflow_app@127.0.0.1:{port}/{restore_database}"
    _run(
        shutil.which("pg_restore") or "pg_restore",
        "--dbname", f"postgresql://postgres@127.0.0.1:{port}/{restore_database}",
        str(dump),
    )
    with psycopg.connect(restore_dsn) as connection:
        assert connection.execute(
            "SELECT count(*) FROM rflow.legacy_lead_imports"
        ).fetchone()[0] == 87
        assert connection.execute(
            "SELECT count(*) FROM rflow.legacy_outreach_events"
        ).fetchone()[0] == 330
        assert connection.execute(
            "SELECT count(*) FROM rflow.legacy_messages"
        ).fetchone()[0] == 130
        assert connection.execute(
            "SELECT sending_enabled FROM rflow.send_policy WHERE id=1"
        ).fetchone()[0] in (False, 0)

    with psycopg.connect(
        f"postgresql://postgres@127.0.0.1:{port}/{restore_database}"
    ) as connection:
        assert connection.execute("SELECT count(*) FROM public.leads").fetchone()[0] == 87
        assert connection.execute(
            "SELECT count(*) FROM public.historical_outreach"
        ).fetchone()[0] == 330
        assert connection.execute(
            "SELECT count(*) FROM public.outreach_messages"
        ).fetchone()[0] == 130

    async def verify_restored_startup():
        verifier = PostgresBackend()
        try:
            await verifier.check_schema(restore_dsn)
        finally:
            for key, pool in list(verifier._pools.items()):
                if key[0] == id(asyncio.get_running_loop()):
                    await pool.close()

    asyncio.run(verify_restored_startup())

    # Prove recovery after the source database is gone, not only a second copy.
    _psql(port, "DROP DATABASE postgres", database="template1")
    _psql(port, "CREATE DATABASE postgres", database="template1")
    _run(
        shutil.which("pg_restore") or "pg_restore",
        "--dbname", f"postgresql://postgres@127.0.0.1:{port}/postgres",
        str(dump),
    )
    with psycopg.connect(f"postgresql://postgres@127.0.0.1:{port}/postgres") as connection:
        assert connection.execute(
            "SELECT count(*) FROM rflow.legacy_lead_imports"
        ).fetchone()[0] == 87
        assert connection.execute(
            "SELECT count(*) FROM public.historical_outreach"
        ).fetchone()[0] == 330


async def _exercise_postgres_data_path(port: int, dsn: str):
    locator = "pg:" + dsn
    state = StateManager(locator)
    await state.init_db()
    company = Company(
        name="Fictional R FLOW Integration Company",
        domain="rflow-fixture.example",
        website="https://rflow-fixture.example",
        source="operator_fixture",
        source_url="https://rflow-fixture.example/about",
    )
    company_id = await state.add_company(company)
    prospect = Prospect(
        company_id=company_id, first_name="Casey", last_name="Example",
        email="casey@rflow-fixture.example", email_verified=True,
        email_status="verified", title="Operations Lead",
        source="operator_fixture", source_url="https://rflow-fixture.example/team",
        company=company.name,
    )
    prospect_id = await state.add_prospect(prospect)
    stored_prospect = await state.get_prospect(prospect_id)
    assert stored_prospect and stored_prospect.contact_id
    assert len(await state.get_contacts_for_company(company_id)) == 1

    profile = {"name": company.name, "website": company.website}
    fact = {
        "fact_key": "description", "value": "Fictional integration fixture",
        "classification": "verified",
        "source_url": "https://rflow-fixture.example/about",
        "observed_at": "2026-01-02T03:04:05Z",
        "verified_at": "2026-01-02T03:04:05Z",
        "confidence": 1.0,
    }
    assert await state.record_company_profile(
        company_id, profile, [fact], source="operator_fixture",
        source_url=fact["source_url"],
    ) == 1
    assert await state.record_company_profile(
        company_id, profile | {"revision": 2}, [fact], source="operator_fixture",
        source_url=fact["source_url"],
    ) == 2

    await state.verify_outreach_recipient_identity(
        prospect_id, company_source="https://rflow-fixture.example/about",
        contact_source="https://rflow-fixture.example/team",
    )
    now = datetime.now(UTC)
    await state.store_outreach_authorization(Authorization(
        company_id=company_id, email=prospect.email,
        contact_source="https://rflow-fixture.example/team",
        sender_legal_name="Fictional Sender Ltd",
        purpose="Respond to a requested business inquiry",
        basis="prior_consent", basis_reason="The recipient requested a response",
        contact_type="business", evidence_ref="synthetic-operator-record",
        reviewed_by="Fictional Operator", verified_at=now,
        granted_at=now, expires_at=now + timedelta(days=30),
        prior_informed_consent=True, gdpr_basis_documented=True,
        transparency_documented=True,
    ))
    context = await state.get_outreach_context_for_draft(prospect_id)
    assert context["eligible"] is True, context["blockers"]

    second = Prospect(
        company_id=company_id, first_name="Jordan", last_name="Example",
        email="jordan@rflow-fixture.example", email_verified=True,
        email_status="verified", title="Team Member",
        source="operator_fixture", source_url="https://rflow-fixture.example/team",
        company=company.name,
    )
    second_id = await state.add_prospect(second)
    pending_colleague = await state.add_outbox_item(
        prospect_id=second_id, to_email=second.email, subject="synthetic",
        body="synthetic", send_at=datetime.now(UTC).isoformat(),
        status="pending_review", campaign_id="rflow-reply-stop",
    )
    assert pending_colleague
    assert len(await state.get_contacts_for_company(company_id)) == 2

    shared = Prospect(
        company_id=company_id, email="team@rflow-fixture.example",
        email_verified=True, email_status="verified", title="Company inbox",
        source="company_inbox", source_url="https://rflow-fixture.example/contact",
        company=company.name,
    )
    shared_id = await state.add_prospect(shared)
    async with state._connect() as db:
        shared_row = await (await db.execute(
            """SELECT c.contact_type,a.is_shared FROM prospects p
               JOIN contacts c ON c.id=p.contact_id
               JOIN contact_addresses a ON a.contact_id=c.id
               WHERE p.id=?""",
            (shared_id,),
        )).fetchone()
    assert tuple(shared_row) == ("shared_mailbox", 1)
    with pytest.raises(ValueError, match="shared or unresolved"):
        await state.verify_outreach_recipient_identity(
            shared_id, company_source="https://rflow-fixture.example/about",
            contact_source="https://rflow-fixture.example/contact",
        )

    outbox_id = await state.add_outbox_item(
        prospect_id=prospect_id, to_email=prospect.email,
        subject="Approved synthetic message", body="Approved synthetic body",
        send_at=datetime.now(UTC).isoformat(),
        status="pending_review", campaign_id="rflow-fake-send",
    )
    assert outbox_id and await state.approve_outbox(outbox_id) == 1
    await state.set_setting("operator_center.pause_all", "1")
    _psql(port, "UPDATE rflow.send_policy SET sending_enabled=1 WHERE id=1")
    try:
        assert await state.claim_outbox_item(outbox_id) is False
        await state.set_setting("operator_center.pause_all", "0")
        await state.update_outbox_item(outbox_id, subject="Tampered after approval")
        assert await state.claim_outbox_item(outbox_id) is False

        await state.update_outbox_item(outbox_id, status="pending_review")
        assert await state.edit_outbox_draft(
            outbox_id, "Approved synthetic message", "Approved synthetic body",
        ) == 1
        assert await state.approve_outbox(outbox_id) == 1

        class FakeMailProvider:
            def __init__(self):
                self.calls = []

            async def send(self, item):
                self.calls.append(item["id"])
                return "<fake-provider-message@example.test>"

        provider = FakeMailProvider()
        if await state.claim_outbox_item(outbox_id):
            item = await state.get_outbox_item(outbox_id)
            provider_message_id = await provider.send(item)
            await state.update_outbox_item(
                outbox_id, expected_status="sending", status="sent",
                message_id=provider_message_id,
                sent_at=datetime.now(UTC).isoformat(),
            )
        assert provider.calls == [outbox_id]
        assert await state.claim_outbox_item(outbox_id) is False
        await state.validate_outbox_claims(
            outbox_id, final_decision="provider_confirmed_sent",
            provider_confirmation={
                "provider": "synthetic", "status": "accepted",
                "message_id": provider_message_id,
            },
        )
        claim_review = await state.get_email_claim_review(outbox_id)
        assert claim_review["final_decision"] == "provider_confirmed_sent"
        assert claim_review["provider_confirmation"]["message_id"] == provider_message_id
        assert len(context["messages"]) == 0

        conversation = Conversation(
            id="", prospect_id=prospect_id, campaign_id="rflow-integration-campaign",
            status="needs_human",
        )
        conversation_id = await state.add_conversation(conversation)
        inbox_id, inserted = await state.store_inbox_message({
            "mailbox_id": "integration-mailbox", "provider_id": "synthetic-inbound-1",
            "from_email": prospect.email, "to_email": "operator@example.test",
            "subject": "Fictional customer inquiry", "body": "Please send the details.",
            "message_id": "<synthetic-inbound-1@example.test>",
            "in_reply_to": "<fake-provider-message@example.test>",
            "thread_ref": "<synthetic-thread@example.test>",
            "date": "2026-01-02T03:04:05Z", "folder": "INBOX",
            "has_attachments": True,
            "uidvalidity": "12", "uid": "41",
            "prospect_id": prospect_id, "conversation_id": conversation_id,
        })
        assert inserted
        duplicate_id, duplicate_inserted = await state.store_inbox_message({
            "mailbox_id": "integration-mailbox", "provider_id": "synthetic-inbound-1",
            "from_email": prospect.email, "to_email": "operator@example.test",
            "subject": "Fictional customer inquiry", "body": "Please send the details.",
            "message_id": "<synthetic-inbound-1@example.test>",
            "date": "2026-01-02T03:04:05Z", "folder": "INBOX",
            "uidvalidity": "12", "uid": "41",
            "prospect_id": prospect_id, "conversation_id": conversation_id,
        })
        assert duplicate_id == inbox_id and not duplicate_inserted
        stored_inbox = await state.get_inbox_message(inbox_id)
        assert stored_inbox["folder"] == "inbox"
        assert stored_inbox["attachment_status"] == "detected_not_stored"
        assert "original mailbox" in stored_inbox["attachment_notice"]
        assert (await state.advance_imap_sync_state(
            "integration-mailbox", "INBOX", "12", "41"
        ))["last_uid"] == "41"
        changed_epoch_id, epoch_inserted = await state.store_inbox_message({
            "mailbox_id": "integration-mailbox", "provider_id": "synthetic-inbound-2",
            "from_email": prospect.email, "to_email": "operator@example.test",
            "subject": "Fictional customer inquiry", "body": "Same header, new UID epoch.",
            "message_id": "<synthetic-inbound-1@example.test>",
            "date": "2026-01-02T03:05:05Z", "folder": "INBOX",
            "uidvalidity": "13", "uid": "1",
            "prospect_id": prospect_id, "conversation_id": conversation_id,
        })
        assert changed_epoch_id != inbox_id and epoch_inserted
        assert len(await state.list_inbox_messages()) == 2
        checkpoint = await state.advance_imap_sync_state(
            "integration-mailbox", "INBOX", "13", "1"
        )
        assert (checkpoint["uidvalidity"], checkpoint["last_uid"]) == ("13", "1")
        after_send = await state.get_outreach_context_for_draft(prospect_id)
        assert len(after_send["profile_history"]) == 2
        assert len(after_send["inbox_history"]) == 2
        assert len(after_send["conversations"]) == 1
        assert any(message["direction"] == "outbound" for message in after_send["messages"])
        assert await state.stop_company(prospect_id) == 1
        assert (await state.get_outbox_item(pending_colleague))["status"] == "cancelled"
    finally:
        _psql(port, "UPDATE rflow.send_policy SET sending_enabled=0 WHERE id=1")
        storage_backend, _ = split(locator)
        for key, pool in list(storage_backend._pools.items()):
            if key[0] == id(asyncio.get_running_loop()):
                await pool.close()

    storage.unregister_backend("pg")
    restarted_backend = PostgresBackend()
    storage.register_backend("pg", restarted_backend)
    restarted = StateManager(locator)
    await restarted.init_db()
    assert await restarted.get_company(company_id)
    restored_inbox = await restarted.get_inbox_message(inbox_id)
    assert restored_inbox["body"] == "Please send the details."
    assert restored_inbox["attachment_status"] == "detected_not_stored"
    assert (await restarted.get_outbox_item(outbox_id))["status"] == "sent"
    assert len(await restarted.list_inbox_messages()) == 2
    checkpoint = await restarted.get_imap_sync_state("integration-mailbox")
    assert (checkpoint["uidvalidity"], checkpoint["last_uid"]) == ("13", "1")
    storage_backend, _ = split(locator)
    for key, pool in list(storage_backend._pools.items()):
        if key[0] == id(asyncio.get_running_loop()):
            await pool.close()


def test_v30_to_v47_import_rls_and_startup_contract(tmp_path, monkeypatch):
    for binary in ("initdb", "pg_ctl", "psql", "pg_dump", "pg_restore", "bash"):
        if not shutil.which(binary):
            pytest.skip(f"{binary} is not installed")
    port = _free_port()
    data_dir = tmp_path / "pgdata"
    log_file = tmp_path / "postgres.log"
    _run(
        shutil.which("initdb") or "initdb",
        "--no-locale", "-E", "UTF8", "--auth-local=trust",
        "--auth-host=trust", "-U", "postgres", "-D", str(data_dir),
    )
    _run(
        shutil.which("pg_ctl") or "pg_ctl", "-D", str(data_dir),
        "-o", f"-h 127.0.0.1 -p {port} -c unix_socket_directories=",
        "-l", str(log_file), "-w", "start",
    )
    try:
        dsn = f"postgresql://postgres@127.0.0.1:{port}/postgres"
        with psycopg.connect(dsn) as connection:
            baseline = build_baseline_migration(30, include_security=False)
            assert apply_postgres_migration(connection, baseline) is True
            assert apply_postgres_migration(connection, baseline) is False
        _psql(
            port,
            """CREATE ROLE rflow_owner NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
                   NOINHERIT NOBYPASSRLS NOREPLICATION;
               CREATE ROLE rflow_migrator NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
                   NOINHERIT NOBYPASSRLS NOREPLICATION;
               CREATE ROLE rflow_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
                   NOINHERIT NOBYPASSRLS NOREPLICATION;
               CREATE ROLE rflow_authorizer LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
                   NOINHERIT NOBYPASSRLS NOREPLICATION;
               CREATE ROLE anon NOLOGIN NOSUPERUSER NOBYPASSRLS;
               CREATE ROLE authenticated NOLOGIN NOSUPERUSER NOBYPASSRLS;
               CREATE TABLE public.leads(id uuid PRIMARY KEY,email text,status text);
               CREATE TABLE public.historical_outreach(
                   id uuid PRIMARY KEY,email text,company_domain text,company_name text);
               CREATE TABLE public.outreach_messages(
                   id uuid PRIMARY KEY,to_email text,status text,sent_at text);
               CREATE TABLE public.action_tokens(id uuid PRIMARY KEY);""",
        )

        leads, outreach, messages = synthetic_legacy_rows()
        with psycopg.connect(
            f"postgresql://postgres@127.0.0.1:{port}/postgres", row_factory=dict_row,
        ) as connection:
            connection.cursor().executemany(
                "INSERT INTO public.leads(id,email,status) VALUES (%s,%s,%s)",
                [(row["id"], row.get("email"), row.get("status")) for row in leads],
            )
            connection.cursor().executemany(
                """INSERT INTO public.historical_outreach
                   (id,email,company_domain,company_name) VALUES (%s,%s,%s,%s)""",
                [(row["id"], row.get("email"), row.get("company_domain"),
                  row.get("company_name")) for row in outreach],
            )
            connection.cursor().executemany(
                """INSERT INTO public.outreach_messages(id,to_email,status,sent_at)
                   VALUES (%s,%s,%s,%s)""",
                [(row["id"], row.get("to_email"), row.get("status"),
                  row.get("sent_at")) for row in messages],
            )
        with psycopg.connect(dsn) as migration_connection:
            for from_version in range(30, SCHEMA_VERSION):
                if from_version == 46:
                    migration_connection.execute("SET LOCAL search_path TO rflow, public")
                    migration_connection.execute(
                        OUTREACH_LEDGER_SCHEMA_SQL,
                        prepare=False,
                    )
                    migration_connection.commit()
                migration = build_incremental_migration(from_version)
                assert apply_postgres_migration(migration_connection, migration) is True
                assert apply_postgres_migration(migration_connection, migration) is False

        backend = PostgresBackend()

        async def import_rows(rows):
            db = await backend.connect(dsn, timeout=5)
            try:
                await db.execute("SET ROLE rflow_migrator")
                return await import_legacy_history(
                    db, leads=rows[0], historical_outreach=rows[1],
                    outreach_messages=rows[2],
                )
            finally:
                await db.close()
                for key, pool in list(backend._pools.items()):
                    if key[0] == id(asyncio.get_running_loop()):
                        await pool.close()

        result = asyncio.run(import_rows((leads, outreach, messages)))
        assert result["counts"] == {
            "leads": 87, "historical_outreach": 330, "outreach_messages": 130,
        }
        assert result["reconciliation_count"] == 30
        repeat = asyncio.run(import_rows((leads, outreach, messages)))
        assert repeat["counts"] == result["counts"]
        _psql(port, file=os.path.join(
            os.path.dirname(__file__), "../ops/postgres/validate_import.sql"
        ))
        with psycopg.connect(dsn) as connection:
            for table in ("leads", "historical_outreach", "outreach_messages", "action_tokens"):
                connection.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
                connection.execute(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
            connection.execute("GRANT USAGE ON SCHEMA public TO anon, authenticated")
            connection.execute(
                "GRANT SELECT ON ALL TABLES IN SCHEMA public TO anon, authenticated"
            )

        with psycopg.connect(dsn, row_factory=dict_row) as connection:
            for role in ("anon", "authenticated"):
                connection.execute(f"SET ROLE {role}")
                for table in (
                    "leads", "historical_outreach", "outreach_messages", "action_tokens",
                ):
                    assert connection.execute(
                        f"SELECT count(*) FROM public.{table}"
                    ).fetchone()["count"] == 0
                connection.execute("RESET ROLE")
            assert connection.execute(
                """SELECT count(*) FROM rflow.reconciliation_queue
                   WHERE source_table='outreach_messages'
                     AND reason_code='draft_with_sent_at'"""
            ).fetchone()["count"] == 30
            assert connection.execute(
                """SELECT count(*) FROM rflow.outbox"""
            ).fetchone()["count"] == 0
            assert connection.execute(
                """SELECT sending_enabled FROM rflow.send_policy WHERE id=1"""
            ).fetchone()["sending_enabled"] in (False, 0)
            source_row = connection.execute(
                """SELECT source_payload FROM rflow.legacy_lead_imports
                   WHERE source_id=%s""",
                (leads[0]["id"],),
            ).fetchone()
            assert json.loads(source_row["source_payload"]) == leads[0]

        role_script = os.path.join(
            os.path.dirname(__file__), "..", "ops", "postgres", "create_app_role.sql",
        )
        _psql(port, file=role_script)
        app_dsn = f"postgresql://rflow_app@127.0.0.1:{port}/postgres"
        authorizer_dsn = f"postgresql://rflow_authorizer@127.0.0.1:{port}/postgres"
        monkeypatch.setenv("RFLOW_AUTHORIZER_DATABASE_URL", authorizer_dsn)
        async def check_schema(dsn_to_check):
            verifier = PostgresBackend()
            try:
                await verifier.check_schema(dsn_to_check)
            finally:
                for key, pool in list(verifier._pools.items()):
                    if key[0] == id(asyncio.get_running_loop()):
                        await pool.close()

        asyncio.run(check_schema(app_dsn))
        with psycopg.connect(dsn) as connection:
            assert connection.execute(
                "SELECT version FROM rflow.schema_status WHERE singleton=TRUE"
            ).fetchone()[0] == SCHEMA_VERSION
            assert connection.execute(
                "SELECT count(*) FROM rflow.runtime_state"
            ).fetchone()[0] == 3
        with pytest.raises(PostgresSchemaError, match="non-privileged"):
            asyncio.run(check_schema(dsn))

        async def verify_sending_stays_disabled():
            locator = "pg:" + app_dsn
            state = StateManager(locator)
            storage_backend, _ = split(locator)
            try:
                item_id = await state.add_outbox_item(
                    prospect_id="synthetic-prospect", to_email="contact@example.test",
                    subject="synthetic", body="synthetic", send_at="2026-01-01T00:00:00",
                    status="approved",
                )
                assert item_id
                return await state.claim_outbox_item(item_id)
            finally:
                for key, pool in list(storage_backend._pools.items()):
                    if key[0] == id(asyncio.get_running_loop()):
                        await pool.close()

        assert asyncio.run(verify_sending_stays_disabled()) is False
        with psycopg.connect(app_dsn, autocommit=True) as connection:
            assert connection.execute("SELECT count(*) FROM rflow.companies").fetchone()[0] == 0
            for table in (
                "leads", "historical_outreach", "outreach_messages", "action_tokens",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    connection.execute(f"SELECT count(*) FROM public.{table}").fetchone()
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                connection.execute(
                    "UPDATE rflow.send_policy SET sending_enabled=1 WHERE id=1"
                )
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                connection.execute("DELETE FROM rflow.suppressions")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                connection.execute(
                    "UPDATE rflow.suppressions SET active=0 WHERE value='person@example.test'"
                )
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                connection.execute(
                    """INSERT INTO rflow.outreach_authorizations
                       (email,evidence_json,status,recipient_email,evidence_source,verified_at,
                        expires_at,scope,company_id)
                       VALUES ('person@example.test','{}','verified','person@example.test',
                               'forged','2099-01-01','2099-01-01','sales','company')"""
                )
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                connection.execute(
                    "SELECT rflow.record_outreach_authorization(%s::jsonb)",
                    ('{"email":"forged@example.test","status":"verified"}',),
                )
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                connection.execute(
                    "UPDATE rflow.schema_status SET historical_imported=FALSE"
                )
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                connection.execute("SELECT rflow.validate_legacy_import()")
            connection.execute(
                """INSERT INTO rflow.audit_log
                   (id,actor_id,action,entity_type,entity_id,details_json)
                   VALUES ('integration-audit','test','insert','test','1','{}')"""
            )
            assert connection.execute(
                "SELECT count(*) FROM rflow.audit_log WHERE id='integration-audit'"
            ).fetchone()[0] == 1
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                connection.execute(
                    "UPDATE rflow.audit_log SET action='changed' "
                    "WHERE id='integration-audit'"
                )

        _psql(port, "UPDATE rflow.send_policy SET sending_enabled=1 WHERE id=1")
        with pytest.raises(PostgresSchemaError, match="Sending must remain disabled"):
            asyncio.run(check_schema(app_dsn))
        _psql(port, "UPDATE rflow.send_policy SET sending_enabled=0 WHERE id=1")

        now = datetime.now(UTC)
        authorization = Authorization(
            company_id="synthetic-company", email="person@example.test",
            contact_source="https://example.test/contact",
            sender_legal_name="Fictional Sender Ltd",
            purpose="Respond to a requested business inquiry",
            basis="prior_consent", basis_reason="The recipient requested a response",
            contact_type="business", evidence_ref="operator-record-1",
            reviewed_by="Fictional Operator", verified_at=now,
            granted_at=now, expires_at=now + timedelta(days=30),
            prior_informed_consent=True, gdpr_basis_documented=True,
            transparency_documented=True,
        )

        async def store_authorization():
            state = StateManager("pg:" + app_dsn)
            backend, _ = split("pg:" + app_dsn)
            try:
                await state.store_outreach_authorization(authorization)
            finally:
                for key, pool in list(backend._pools.items()):
                    if key[0] == id(asyncio.get_running_loop()):
                        await pool.close()

        asyncio.run(store_authorization())
        with psycopg.connect(app_dsn, autocommit=True) as connection:
            assert connection.execute(
                """SELECT status FROM rflow.outreach_authorizations
                   WHERE email='person@example.test'"""
            ).fetchone()[0] == "verified"

        asyncio.run(_exercise_postgres_data_path(port, app_dsn))
        asyncio.run(check_schema(app_dsn))
        _backup_restore_rehearsal(port, tmp_path)

        _psql(port, "GRANT UPDATE ON rflow.suppressions TO rflow_app")
        with pytest.raises(PostgresSchemaError, match="Runtime authorization"):
            asyncio.run(check_schema(app_dsn))
        _psql(port, "REVOKE UPDATE ON rflow.suppressions FROM rflow_app")

        _psql(port, "ALTER TABLE rflow.suppressions DROP CONSTRAINT ck_suppressions_valid")
        with pytest.raises(PostgresSchemaError, match="integrity constraints"):
            asyncio.run(check_schema(app_dsn))
        _psql(
            port,
            """ALTER TABLE rflow.suppressions ADD CONSTRAINT ck_suppressions_valid
               CHECK (kind IN ('address','domain') AND value!='' AND active IN (0,1))""",
        )

        _psql(port, "DROP INDEX rflow.uq_messages_provider_id")
        with pytest.raises(PostgresSchemaError, match="indexes"):
            asyncio.run(check_schema(app_dsn))
        _psql(
            port,
            """CREATE UNIQUE INDEX uq_messages_provider_id
               ON rflow.messages(mailbox_id,folder,provider_id)
               WHERE provider_id!=''""",
        )

        changed_rows = [dict(row) for row in leads]
        changed_rows[0]["status"] = "changed-payload"
        with pytest.raises(LegacyImportConflict):
            asyncio.run(import_rows((changed_rows, outreach, messages)))

        _psql(port, "UPDATE rflow.schema_status SET version=30 WHERE singleton=TRUE")
        with pytest.raises(PostgresSchemaError, match="migration checksums"):
            asyncio.run(check_schema(app_dsn))
        _psql(
            port,
            f"UPDATE rflow.schema_status SET version={SCHEMA_VERSION} WHERE singleton=TRUE",
        )
        _psql(port, "DROP INDEX rflow.idx_knowledge_entries_classification")
        with pytest.raises(PostgresSchemaError, match="v44 indexes are missing"):
            asyncio.run(check_schema(app_dsn))
        _psql(
            port,
            """CREATE INDEX idx_knowledge_entries_classification
               ON rflow.knowledge_entries(claim_classification,category)""",
        )
        _psql(port, "DROP INDEX rflow.uq_ai_budget_config_env")
        with pytest.raises(PostgresSchemaError, match="v46 indexes are missing"):
            asyncio.run(check_schema(app_dsn))
        _psql(
            port,
            """CREATE UNIQUE INDEX uq_ai_budget_config_env
               ON rflow.ai_budget_config(key,environment)""",
        )
        _psql(port, "DROP TABLE rflow.email_attachments")
        with pytest.raises(PostgresSchemaError, match="tables are missing"):
            asyncio.run(check_schema(app_dsn))
    finally:
        _run(
            shutil.which("pg_ctl") or "pg_ctl", "-D", str(data_dir), "-m", "fast", "-w", "stop",
        )
