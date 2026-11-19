import asyncio
import sqlite3

import pytest
from fastapi.testclient import TestClient

import sellbird.dashboard as dash
from sellbird.state import StateManager

ORIGIN = "http://127.0.0.1:5555"


@pytest.fixture
def acquisition_env(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    db_path = data / "sellbird.db"
    config_path = tmp_path / "sellbird.local.yaml"
    config_path.write_text(
        "persona:\n  name: Example Operator\n  company: Example Company\n"
        "  role: Owner\n  email: operator@example.com\n  linkedin: ''\n  tone: Professional\n"
        "product:\n  name: Example product\n  description: Example service\n"
        "  pricing: Example pricing\n  key_benefits: [Example benefit]\n"
        "  objection_responses: {example: Example response}\n"
        "icp:\n  industries: [example services]\n  company_size: any\n"
        "  geography: [Example City]\n  titles: [Owner]\n"
        "channels:\n  email:\n    enabled: false\n    max_daily_sends: 5\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(dash, "DB_PATH", db_path)
    monkeypatch.setattr(dash, "_resolve_config_file", lambda: config_path)
    monkeypatch.setattr(dash, "_acquisition_task", None)
    monkeypatch.setattr(dash, "_acquisition_report", None)
    dash.token_store.configure(data / "dashboard-token")
    asyncio.run(StateManager(db_path=str(db_path)).init_db())
    return {"db": db_path, "config": config_path, "token": dash.token_store.get()}


@pytest.fixture
def client(acquisition_env):
    with TestClient(
        dash.app,
        base_url=ORIGIN,
        headers={"Authorization": f"Bearer {acquisition_env['token']}"},
    ) as test_client:
        yield test_client


def test_acquisition_settings_api_saves_bounded_settings_and_backup(client, acquisition_env):
    response = client.post(
        "/api/acquisition/settings",
        json={
            "enabled": False,
            "mode": "draft",
            "draft_target": 10,
            "max_daily_sends": 5,
            "max_hourly_sends": 4,
            "min_send_interval_minutes": 45,
            "weekdays": list(range(7)),
            "allowed_sources": ["osm"],
        },
    )

    assert response.status_code == 200
    result = response.json()
    assert result["settings"]["draft_target"] == 10
    assert result["settings"]["max_daily_sends"] == 5
    assert result["settings"]["max_hourly_sends"] == 4
    assert result["settings"]["min_send_interval_minutes"] == 45
    assert (acquisition_env["config"].parent / result["settings"]["backup"]).is_file()
    assert "enabled: false" in acquisition_env["config"].read_text(encoding="utf-8")


def test_acquisition_settings_refuse_reenabling_retired_schedule(client, acquisition_env):
    original = acquisition_env["config"].read_text(encoding="utf-8")

    response = client.post("/api/acquisition/settings", json={"enabled": True})

    assert response.status_code == 400
    assert "retired" in response.json()["message"].lower()
    assert acquisition_env["config"].read_text(encoding="utf-8") == original
    assert not list(acquisition_env["config"].parent.glob("*.bak"))


def test_acquisition_settings_api_rejects_out_of_bounds_without_writing(client, acquisition_env):
    original = acquisition_env["config"].read_text(encoding="utf-8")

    response = client.post("/api/acquisition/settings", json={"max_daily_sends": 6})

    assert response.status_code == 400
    assert acquisition_env["config"].read_text(encoding="utf-8") == original
    assert not list(acquisition_env["config"].parent.glob("*.bak"))


def test_stopping_without_a_job_does_not_change_global_controls(client, acquisition_env):
    response = client.post("/api/acquisition/stop")

    assert response.status_code == 409
    with sqlite3.connect(acquisition_env["db"]) as db:
        settings = dict(db.execute("SELECT key, value FROM settings"))
    assert "sending_paused" not in settings
    assert "discovery_paused" not in settings
    assert "operator_center.pause_all" not in settings


def test_acquisition_status_is_idle_without_starting_work(client):
    response = client.get("/api/acquisition/status")

    assert response.status_code == 200
    assert response.json()["job"]["status"] == "idle"
    assert not response.json()["job"]["worker_active"]


def test_go_starts_next_persisted_stage_without_running_a_provider(client, monkeypatch):
    from sellbird.acquisition_engine import AcquisitionEngine

    async def finish_mocked_job(self, job_id):
        await self._set_job(job_id, "completed", finished=True, release_worker=True)

    monkeypatch.setattr(AcquisitionEngine, "run", finish_mocked_job)
    response = client.post("/api/acquisition/start/next")

    assert response.status_code == 200
    result = response.json()
    assert result["success"]
    assert result["stage"] == "discover"
    status = client.get("/api/acquisition/status").json()["job"]
    assert status["status"] in ("running", "completed")
