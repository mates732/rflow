"""The simplified rFlow dashboard's own endpoints: the overview numbers, the
lead detail edit, and changing a draft's recipient before it is approved.

These back the five-screen UI. They are read-mostly and deliberately narrow:
nothing here changes the pipeline, the follow-up schedule or the schema.
"""

import asyncio
import json
import sqlite3
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import rflow.dashboard as dash
from rflow.state import StateManager


@pytest.fixture
def client(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "rflow.db"
        monkeypatch.setattr(dash, "DB_PATH", db)
        monkeypatch.setattr(dash, "WEB_DIR", Path(__file__).resolve().parent.parent / "rflow" / "web")
        dash.token_store.configure(Path(tmp) / "data" / "dashboard-token")
        token = dash.token_store.get()
        with TestClient(dash.app, base_url="http://127.0.0.1:5555",
                        headers={"Authorization": f"Bearer {token}"}) as c:
            c.db_path = db
            yield c


def _sql(db, query, params=()):
    with sqlite3.connect(db) as conn:
        conn.execute(query, params)
        conn.commit()


def test_the_dashboard_serves_the_five_screen_shell(client):
    page = client.get("/")
    assert page.status_code == 200
    html = page.text
    assert '<html lang="cs">' in html
    for label in ("Přehled", "Firmy a kontakty", "E-mailové kampaně", "Konverzace", "Nastavení"):
        assert ">" + label + "<" in html
    # The removed screens keep their API and data, but leave the navigation.
    for gone in ("signals", "discover", "acquisition", "operator", "usage", "controls", "help"):
        assert "rflowTab('" + gone + "'" not in html
    assert "showTab(" not in html
    script = client.get("/static/rflow.js")
    assert script.status_code == 200 and "loadPrehled" in script.text


def test_overview_counts_what_the_first_screen_shows(client):
    asyncio.run(StateManager(str(client.db_path)).init_db())
    _sql(client.db_path, "INSERT INTO companies (id, name) VALUES ('co1', 'Acme Roofing')")
    for pid, status in (("p1", "new"), ("p2", "contacted"), ("p3", "replied")):
        _sql(client.db_path, "INSERT INTO prospects (id, first_name, status) VALUES (?, 'X', ?)",
             (pid, status))
    _sql(client.db_path, "INSERT INTO outbox (id, to_email, status) VALUES ('o1', 'a@acme.test', 'sent')")
    _sql(client.db_path, "INSERT INTO outbox (id, to_email, status) VALUES ('o2', 'b@acme.test', 'pending_review')")
    _sql(client.db_path, "INSERT INTO conversations (id, prospect_id, intent, stage) "
                         "VALUES ('c1', 'p3', 'question', 'engaged')")
    _sql(client.db_path, "INSERT INTO conversations (id, prospect_id, intent, stage) "
                         "VALUES ('c2', 'p3', 'interested', 'presenting')")
    _sql(client.db_path, "INSERT INTO campaigns (id, name, status) VALUES ('k1', 'Roofers', 'active')")

    data = client.get("/api/overview").json()
    assert data["companies"] == 1
    assert data["contacts"] == 3
    assert data["emails_sent"] == 1
    assert data["replies"] == 2
    assert data["positive_replies"] == 1
    assert data["campaigns"] == {"total": 1, "by_status": {"active": 1}, "running": 1}
    assert data["outbox"] == {"awaiting_approval": 1, "scheduled": 0}
    assert data["sending_paused"] is False
    assert data["last_activity"] is None


def test_the_overview_knows_when_sending_is_paused(client):
    from rflow.state import StateManager as SM

    async def pause():
        state = SM(str(client.db_path))
        await state.init_db()
        await state.set_setting("sending_paused", "paused from dashboard")

    asyncio.run(pause())
    data = client.get("/api/overview").json()
    assert data["sending_paused"] is True
    assert data["sending_paused_reason"] == "paused from dashboard"


def test_editing_a_lead_changes_only_its_own_details(client):
    asyncio.run(StateManager(str(client.db_path)).init_db())
    _sql(client.db_path, "INSERT INTO prospects (id, first_name, last_name, email, email_status, "
                         "status) VALUES ('p1', 'Sam', 'Reyes', 'sam@acme.test', 'verified', 'contacted')")

    r = client.post("/api/prospects/p1/profile",
                    json={"first_name": "Samantha", "title": "Owner", "status": "replied"})
    assert r.status_code == 200
    row = r.json()["prospect"]
    assert row["first_name"] == "Samantha" and row["title"] == "Owner"
    assert row["status"] == "contacted"          # pipeline state is not editable here
    assert row["email_status"] == "verified"     # the address didn't change


def test_a_corrected_address_goes_back_to_unverified(client):
    asyncio.run(StateManager(str(client.db_path)).init_db())
    _sql(client.db_path, "INSERT INTO prospects (id, first_name, email, email_status, email_verified) "
                         "VALUES ('p1', 'Sam', 'sam@acme.test', 'verified', 1)")

    r = client.post("/api/prospects/p1/profile", json={"email": "sam.reyes@acme.test"})
    assert r.status_code == 200
    row = r.json()["prospect"]
    assert row["email"] == "sam.reyes@acme.test"
    assert row["email_status"] == "guess" and row["email_verified"] == 0


def test_a_lead_edit_refuses_unknown_fields_and_bad_addresses(client):
    asyncio.run(StateManager(str(client.db_path)).init_db())
    _sql(client.db_path, "INSERT INTO prospects (id, first_name, email) VALUES ('p1', 'Sam', 'sam@acme.test')")
    assert client.post("/api/prospects/p1/profile", json={"score": 99}).status_code == 400
    assert client.post("/api/prospects/p1/profile", json={"email": "not-an-address"}).status_code == 400
    assert client.post("/api/prospects/missing/profile", json={"title": "Owner"}).status_code == 404


def test_a_draft_can_be_redirected_to_another_recipient(client):
    from tests.test_outbox_review import _seed

    state, item_id = asyncio.run(_seed(client.db_path))
    r = client.post(f"/api/outbox/{item_id}/edit", json={
        "subject": "your portal", "body": "Hello Brightline Portals team,\n\nSam",
        "to_email": "new@brightline.example"})
    assert r.json() == {"success": True}
    item = asyncio.run(state.get_outbox_item(item_id))
    assert item["to_email"] == "new@brightline.example"
    assert item["status"] == "pending_review"


def test_a_manual_reply_is_staged_for_approval(client):
    asyncio.run(StateManager(str(client.db_path)).init_db())
    _sql(client.db_path, "INSERT INTO prospects (id, first_name, email, status) "
                         "VALUES ('p1', 'Sam', 'sam@acme.test', 'replied')")
    _sql(client.db_path, "INSERT INTO conversations (id, prospect_id, status) VALUES ('c1', 'p1', 'open')")
    _sql(client.db_path, "INSERT INTO outbox (id, prospect_id, to_email, subject, status, sent_at) "
                         "VALUES ('o1', 'p1', 'sam@acme.test', 'your portal', 'sent', '2026-01-01T00:00:00')")

    r = client.post("/api/conversations/c1/reply", json={"body": "Díky, úterý mi sedí."})
    assert r.status_code == 200 and r.json()["status"] == "pending_review"
    rows = asyncio.run(dash.query_db(
        "SELECT to_email, subject, body, status, kind FROM outbox WHERE id = ?",
        (r.json()["outbox_id"],)))
    assert rows[0] == {"to_email": "sam@acme.test", "subject": "Re: your portal",
                       "body": "Díky, úterý mi sedí.", "status": "pending_review",
                       "kind": "reply"}


def test_a_manual_reply_refuses_an_opted_out_contact(client):
    asyncio.run(StateManager(str(client.db_path)).init_db())
    _sql(client.db_path, "INSERT INTO prospects (id, first_name, email, status) "
                         "VALUES ('p1', 'Sam', 'sam@acme.test', 'opted_out')")
    _sql(client.db_path, "INSERT INTO conversations (id, prospect_id, status) VALUES ('c1', 'p1', 'closed')")
    r = client.post("/api/conversations/c1/reply", json={"body": "Ahoj"})
    assert r.status_code == 409


def test_a_redirected_draft_refuses_an_opted_out_address(client):
    from tests.test_outbox_review import _seed

    state, item_id = asyncio.run(_seed(client.db_path))

    async def suppress():
        await state.add_suppression("address", "gone@brightline.example", "asked to stop")

    asyncio.run(suppress())
    r = client.post(f"/api/outbox/{item_id}/edit", json={
        "subject": "your portal", "body": "Hello Brightline Portals team,\n\nSam",
        "to_email": "gone@brightline.example"})
    assert r.status_code == 409
    assert asyncio.run(state.get_outbox_item(item_id))["to_email"] != "gone@brightline.example"


def test_unknown_outbox_delivery_can_be_reconciled_by_primary_operator(client):
    state = StateManager(str(client.db_path))
    asyncio.run(state.init_db())
    with sqlite3.connect(client.db_path) as conn:
        conn.execute(
            "INSERT INTO prospects (id,first_name,status) VALUES ('reconcile-p','Fixture','contacted')",
        )
        conn.execute(
            """INSERT INTO outbox
               (id,prospect_id,to_email,subject,body,kind,status,delivery_state,environment)
               VALUES ('reconcile-o','reconcile-p','contact@example.test','Fixture',
                       'Fictional note.','sequence','unknown_delivery',
                       'unknown_delivery',?)""",
            (state.environment,),
        )
        conn.execute(
            """INSERT INTO outbox_attempts (id,outbox_id,idempotency_key,status)
               VALUES ('reconcile-a','reconcile-o','outbox:reconcile-o','unknown_delivery')""",
        )
        conn.commit()
    operator_file = client.db_path.parent / "operator.json"
    operator_file.write_text('{"name":"Fixture Operator"}', encoding="utf-8")
    operator_file.chmod(0o600)

    response = client.post(
        "/api/outbox/reconcile-o/reconcile-delivery",
        json={
            "outcome": "not_sent",
            "evidence": "Checked provider Sent folder; no matching message.",
        },
    )
    assert response.status_code == 200 and response.json()["success"]
    with sqlite3.connect(client.db_path) as conn:
        assert conn.execute(
            "SELECT status,approved_by FROM outbox WHERE id='reconcile-o'",
        ).fetchone() == ("pending_review", "")
        assert conn.execute(
            "SELECT status,error_code FROM outbox_attempts WHERE outbox_id='reconcile-o'",
        ).fetchone() == ("failed", "pre_send_released")
        audit = json.loads(conn.execute(
            "SELECT details_json FROM actions WHERE action_type='outbox_delivery_reconciled'",
        ).fetchone()[0])
    assert audit["actor"] == "Fixture Operator"
