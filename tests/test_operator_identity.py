import json
import os
from pathlib import Path

import pytest

from rflow.operator_center import automatic_reply_allowed
from rflow.operator_identity import (
    OperatorIdentityError,
    operator_config_path,
    read_primary_operator,
)
from rflow.state import StateManager


@pytest.fixture
def dashboard_tokens(tmp_path, monkeypatch):
    import rflow.config as config_module
    from rflow import dashboard, outreach

    data = tmp_path / "data"
    data.mkdir()
    original_user_path = dashboard.token_store.path
    original_agent_path = dashboard.agent_token_store.path
    fixture_config = config_module.load_config(
        str(Path(__file__).parent / "fixtures" / "rflow.yaml"))
    monkeypatch.setattr(dashboard, "DB_PATH", data / "rflow.db")
    monkeypatch.setattr(dashboard, "_resolve_config_file", lambda: tmp_path / "config.yaml")
    monkeypatch.setattr(
        config_module, "load_config", lambda *args, **kwargs: fixture_config)

    async def transport_not_required(config, state=None):
        return False

    monkeypatch.setattr(outreach, "transport_required", transport_not_required)
    dashboard.token_store.configure(data / "dashboard-token")
    dashboard.agent_token_store.configure(data / "agent-token")
    result = {
        "dashboard": dashboard,
        "user": dashboard.token_store.get(),
        "agent": dashboard.agent_token_store.get(),
        "db_path": data / "rflow.db",
    }
    yield result
    dashboard.token_store.configure(original_user_path)
    dashboard.agent_token_store.configure(original_agent_path)


def _write_operator(db_path, payload, mode=0o600):
    path = operator_config_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    if os.name != "nt":
        path.chmod(mode)
    return path


def test_missing_operator_keeps_existing_installation_behavior(tmp_path):
    assert read_primary_operator(tmp_path / "rflow.db") == ""


def test_operator_config_accepts_only_one_name(tmp_path):
    db_path = tmp_path / "rflow.db"
    _write_operator(db_path, {"name": "Alex Example"})

    assert read_primary_operator(db_path) == "Alex Example"

    _write_operator(db_path, {"name": "Alex Example", "team": []})
    with pytest.raises(OperatorIdentityError):
        read_primary_operator(db_path)


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes are not meaningful on Windows")
def test_operator_config_must_be_private(tmp_path):
    db_path = tmp_path / "rflow.db"
    _write_operator(db_path, {"name": "Alex Example"}, mode=0o644)

    with pytest.raises(OperatorIdentityError, match="private"):
        read_primary_operator(db_path)


@pytest.mark.asyncio
async def test_single_operator_disables_automatic_reply_and_audits_manual_review(tmp_path):
    db_path = tmp_path / "rflow.db"
    _write_operator(db_path, {"name": "Alex Example"})
    state = StateManager(str(db_path))
    await state.init_db()

    assert not await automatic_reply_allowed(state, "general_information")

    item_id = await state.add_outbox_item(
        prospect_id="prospect-1", to_email="contact@example.test",
        subject="Hello", body="A draft", send_at="2025-01-01T00:00:00",
    )
    assert item_id
    with pytest.raises(ValueError, match="primary operator"):
        await state.approve_outbox(item_id, approved_by="Someone Else")
    assert await state.approve_outbox(item_id) == 1
    item = await state.get_outbox_item(item_id)
    assert item["approved_by"] == "Alex Example"

    async with state._connect() as db:
        rows = await (await db.execute(
            "SELECT action_type, details_json FROM actions "
            "WHERE action_type='outbox_approved'"
        )).fetchall()
    assert len(rows) == 1
    assert json.loads(rows[0][1]) == {
        "outbox_id": item_id, "reviewed_by": "Alex Example",
    }


@pytest.mark.asyncio
async def test_rejection_is_audited_with_the_primary_operator(tmp_path):
    db_path = tmp_path / "rflow.db"
    _write_operator(db_path, {"name": "Alex Example"})
    state = StateManager(str(db_path))
    await state.init_db()
    item_id = await state.add_outbox_item(
        prospect_id="prospect-1", to_email="contact@example.test",
        subject="Hello", body="A draft", send_at="2025-01-01T00:00:00",
    )

    assert await state.reject_outbox_item(item_id) == 1
    async with state._connect() as db:
        row = await (await db.execute(
            "SELECT details_json FROM actions WHERE action_type='outbox_rejected'"
        )).fetchone()
    assert json.loads(row[0]) == {
        "outbox_id": item_id, "reviewed_by": "Alex Example",
    }


@pytest.mark.asyncio
async def test_single_operator_never_deploys_an_instantly_campaign(tmp_path):
    from types import SimpleNamespace

    from rflow.agents.sender import Sender
    from rflow.config import EnvConfig, load_config

    db_path = tmp_path / "rflow.db"
    _write_operator(db_path, {"name": "Alex Example"})
    state = StateManager(str(db_path))
    await state.init_db()
    config = load_config(str(Path(__file__).parent / "fixtures" / "rflow.yaml"))
    config.channels.email.provider = "instantly"
    config.channels.email.require_approval = False
    sender = Sender(None, state, config, EnvConfig())
    attempted = []

    async def create_campaign(_name):
        attempted.append(True)
        return {"id": "remote-campaign"}

    sender.instantly.create_campaign = create_campaign
    campaign = SimpleNamespace(
        id="campaign-1", name="Fictional campaign",
        sequence=[SimpleNamespace(step=1)],
    )
    await sender._deploy_campaign(campaign)

    assert attempted == []
    async with state._connect() as db:
        row = await (await db.execute(
            "SELECT action_type, details_json FROM actions "
            "WHERE action_type='instantly_campaign_blocked'"
        )).fetchone()
    assert row[0] == "instantly_campaign_blocked"
    assert json.loads(row[1])["reason"] == (
        "single-operator mode requires per-email approval")


def test_agent_token_cannot_approve_outbound_email(dashboard_tokens):
    from fastapi.testclient import TestClient

    dashboard = dashboard_tokens["dashboard"]
    with TestClient(
        dashboard.app, base_url="http://127.0.0.1:5555",
        headers={"Authorization": f"Bearer {dashboard_tokens['agent']}"},
    ) as client:
        response = client.post("/api/outbox/draft-id/approve")

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_dashboard_approval_is_attributed_to_the_primary_operator(
    dashboard_tokens,
):
    from fastapi.testclient import TestClient

    from rflow.models.company import Company
    from rflow.models.conversation import Conversation
    from rflow.models.prospect import Prospect

    db_path = dashboard_tokens["db_path"]
    _write_operator(db_path, {"name": "Alex Example"})
    state = StateManager(str(db_path))
    await state.init_db()
    company_id = await state.add_company(Company(
        name="Example Company", domain="example.com",
    ))
    prospect = Prospect(
        id="", email="contact@example.test", company="Example Company",
        first_name="", last_name="", status="new",
        source_url="https://example.com/contact", company_id=company_id,
        email_status="verified",
    )
    prospect.id = await state.add_prospect(prospect)
    item_id = await state.add_outbox_item(
        prospect_id=prospect.id, to_email=prospect.email,
        subject="Hello", body="A draft", send_at="2025-01-01T00:00:00",
    )
    await state.add_conversation(Conversation(
        id="conversation-1", prospect_id=prospect.id, status="needs_human"))
    dashboard = dashboard_tokens["dashboard"]
    with TestClient(
        dashboard.app, base_url="http://127.0.0.1:5555",
        headers={"Authorization": f"Bearer {dashboard_tokens['user']}"},
    ) as client:
        response = client.post(f"/api/outbox/{item_id}/approve")
        conversations = client.get("/api/conversations").json()
        operator_status = client.get("/api/operator/status").json()["primary_operator"]

    assert response.status_code == 200, response.json()
    assert response.json()["success"]
    item = await state.get_outbox_item(item_id)
    assert item["approved_by"] == "Alex Example"
    [conversation] = conversations
    assert conversation["primary_operator"] == "Alex Example"
    assert operator_status == {
        "name": "Alex Example", "configured": True, "problem": "",
    }


def test_dashboard_refuses_automatic_send_and_reply_modes(
    dashboard_tokens,
):
    from fastapi.testclient import TestClient

    _write_operator(dashboard_tokens["db_path"], {"name": "Alex Example"})
    dashboard = dashboard_tokens["dashboard"]
    with TestClient(
        dashboard.app, base_url="http://127.0.0.1:5555",
        headers={"Authorization": f"Bearer {dashboard_tokens['user']}"},
    ) as client:
        automatic_sending = client.post(
            "/api/sending-mode", json={"mode": "automatic", "confirm": "automatic"})
        automatic_replies = client.post(
            "/api/operator/reply-mode",
            json={"mode": "guarded_automation", "confirmation": "guarded_automation"})
        follow_ups = client.post(
            "/api/operator/automations",
            json={"name": "follow_up_automation", "enabled": True})

    assert automatic_sending.status_code == 409
    assert automatic_replies.status_code == 409
    assert follow_ups.status_code == 409
