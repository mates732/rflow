"""R Flow runtime status must not expose legacy heartbeat controls."""

import pytest
from fastapi.testclient import TestClient

import sellbird.dashboard as dash


@pytest.fixture
def status_client(monkeypatch, tmp_path):
    monkeypatch.setattr(dash, "DB_PATH", tmp_path / "sellbird.db")
    dash.token_store.configure(tmp_path / "data" / "dashboard-token")
    dash.token_store.get()
    with TestClient(
        dash.app,
        base_url="http://127.0.0.1:5555",
        headers={"Authorization": f"Bearer {dash.token_store.get()}"},
    ) as client:
        yield client


def test_system_status_reports_backend_and_manual_default(status_client):
    data = status_client.get("/api/system/status").json()
    assert data["backend"]["state"] == "active"
    assert data["dashboard"]["state"] == "active"
    assert data["database"]["state"] == "not_configured"
    assert data["reply_autonomy"] == {
        "state": "not_configured",
        "mode": "manual_review",
    }
    assert data["claude"]["state"] == "inactive"


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/api/sellbird/status"),
        ("GET", "/api/sellbird/logs"),
        ("POST", "/api/sellbird/start"),
        ("POST", "/api/sellbird/stop"),
    ],
)
def test_legacy_agent_controls_are_not_exposed(status_client, method, path):
    response = status_client.request(method, path)
    assert response.status_code == 404


def test_legacy_run_command_is_a_noop(monkeypatch, capsys):
    import sellbird.main as main_mod

    ran = []
    monkeypatch.setattr(main_mod, "heartbeat", lambda *args, **kwargs: ran.append(True))
    main_mod.main()
    assert ran == []
    assert "no background heartbeat" in capsys.readouterr().out
