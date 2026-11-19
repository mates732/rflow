"""Phase 7.1: the dashboard's Go button showed "Could not control acquisition."

Root cause: a dashboard process started before the Acquisition Engine existed
kept serving the new web UI from disk. POST /api/acquisition/start/next did
not exist there, so FastAPI answered 404 {"detail": "Not Found"} with no
``message`` and the UI fell back to a generic toast. These tests pin the fix:
the backend reports when it is stale, every failure carries a safe reason, and
the Go path itself starts a real, persisted job.
"""

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import sellbird.dashboard as dash
from sellbird.acquisition_engine import AcquisitionEngine
from sellbird.logsafety import sanitize_error
from sellbird.state import StateManager

ORIGIN = "http://127.0.0.1:5555"
APP_JS = Path(dash.__file__).parent / "web" / "app.js"


@pytest.fixture
def env(tmp_path, monkeypatch):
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
    dash.token_store.configure(data / "dashboard-token")
    asyncio.run(StateManager(db_path=str(db_path)).init_db())
    return {"db": db_path, "token": dash.token_store.get()}


@pytest.fixture
def client(env):
    with TestClient(dash.app, base_url=ORIGIN,
                    headers={"Authorization": f"Bearer {env['token']}"}) as http:
        yield http


@pytest.fixture
def idle_worker(monkeypatch):
    """The worker task starts but does no provider work, so the job stays active."""
    started = []

    async def run(self, job_id):
        started.append(job_id)

    monkeypatch.setattr(AcquisitionEngine, "run", run)
    return started


def _failures(db_path):
    with sqlite3.connect(db_path) as db:
        rows = db.execute(
            "SELECT details_json FROM actions WHERE action_type='acquisition_request_failed'"
        ).fetchall()
    return [json.loads(row[0]) for row in rows]


def _settings(db_path):
    with sqlite3.connect(db_path) as db:
        return dict(db.execute("SELECT key, value FROM settings"))


# ── The exact failure: an outdated backend behind the current UI ──

def test_instance_reports_code_version_and_is_public(env):
    with TestClient(dash.app, base_url=ORIGIN) as http:
        info = http.get("/api/instance").json()
    assert info["instance"] == dash.INSTANCE_ID
    assert info["code_version"] == dash.CODE_VERSION
    assert info["stale"] is False


def test_instance_flags_backend_older_than_code_on_disk(env, monkeypatch):
    monkeypatch.setattr(dash, "_code_fingerprint", lambda: "newer-on-disk")
    with TestClient(dash.app, base_url=ORIGIN) as http:
        assert http.get("/api/instance").json()["stale"] is True


def test_route_missing_on_backend_returns_detail_without_message(client):
    # What the pre-Phase 7 server answered: the UI must not rely on `message`.
    response = client.post("/api/acquisition/start/not-a-route/extra")
    assert response.status_code in (404, 405)
    assert "message" not in response.json()


def test_dashboard_explains_refusals_without_a_message():
    source = APP_JS.read_text(encoding="utf-8")
    assert "Could not control acquisition." not in source
    assert "function refusedMessage(path, status, detail)" in source
    assert "if (!result.message) result.message = refusedMessage(path, r.status, result.detail);" in source
    assert "async function checkBackendVersion()" in source
    assert "info.stale === true || !info.code_version" in source
    run = source[source.index("async function runAcquisition"):]
    run = run[:run.index("\n}\n")]
    assert "checkBackendVersion()" in run


def test_desktop_app_returns_false_for_stale_backend_and_lets_launch_handle_it():
    swift = (Path(dash.__file__).parents[1] / "desktop" / "macos" / "SellbirdApp.swift"
             ).read_text(encoding="utf-8")
    reuse = swift[swift.index("private func reuseExistingDashboard"):
                  swift.index("private func dashboardInstance")]
    assert 'running["code_version"]' in reuse
    assert 'running["stale"]' in reuse
    # A stale backend is not thrown at: the dashboard being launched shuts it
    # down gracefully and takes the port. Returning false hands control there.
    assert "return false" in reuse
    assert "throw DesktopError.message" not in reuse


# ── Go: a real, persisted job with a worker ──

def test_go_creates_persisted_job_and_starts_worker(client, env, idle_worker):
    response = client.post("/api/acquisition/start/next")

    assert response.status_code == 200
    body = response.json()
    assert body["success"] and body["job_id"] and body["stage"] == "discover"
    assert idle_worker == [body["job_id"]]
    with sqlite3.connect(env["db"]) as db:
        row = db.execute(
            "SELECT status, stage, worker_active FROM acquisition_jobs WHERE id=?",
            (body["job_id"],)).fetchone()
    assert row == ("running", "discover", 1)
    status = client.get("/api/acquisition/status").json()["job"]
    assert status["job_id"] == body["job_id"] and status["status"] == "running"


def test_second_go_is_refused_while_a_job_is_active(client, env, idle_worker):
    first = client.post("/api/acquisition/start/next").json()
    second = client.post("/api/acquisition/start/next")

    assert second.status_code == 409
    assert "already active" in second.json()["message"]
    assert idle_worker == [first["job_id"]]
    with sqlite3.connect(env["db"]) as db:
        assert db.execute("SELECT COUNT(*) FROM acquisition_jobs").fetchone()[0] == 1
    assert _failures(env["db"])[-1]["http_status"] == 409


def test_pause_then_stop_through_the_api(client, env, idle_worker):
    job_id = client.post("/api/acquisition/start/next").json()["job_id"]

    paused = client.post("/api/acquisition/pause")
    assert paused.status_code == 200 and paused.json()["status"] == "paused"
    stopped = client.post("/api/acquisition/stop")
    assert stopped.status_code == 200 and stopped.json()["status"] == "cancelled"
    with sqlite3.connect(env["db"]) as db:
        assert db.execute("SELECT status FROM acquisition_jobs WHERE id=?",
                          (job_id,)).fetchone()[0] == "cancelled"
    settings = _settings(env["db"])
    assert settings.get("sending_paused", "") == ""
    assert settings.get("operator_center.pause_all", "") == ""


# ── Refusals keep their reason, and are logged ──

def test_pause_all_blocks_go_with_its_reason(client, env, idle_worker):
    asyncio.run(StateManager(db_path=str(env["db"])).set_setting(
        "operator_center.pause_all", "1"))

    response = client.post("/api/acquisition/start/next")

    assert response.status_code == 409
    assert "Pause All" in response.json()["message"]
    assert idle_worker == []
    assert _settings(env["db"])["operator_center.pause_all"] == "1"


def test_missing_permission_blocks_go_and_is_logged(client, env, idle_worker):
    from sellbird.operator_center import set_automation

    asyncio.run(set_automation(StateManager(db_path=str(env["db"])), "lead_discovery", False))

    response = client.post("/api/acquisition/start/next")

    assert response.status_code == 403
    body = response.json()
    assert body["success"] is False and "permission" in body["message"]
    assert body["endpoint"] == "/api/acquisition/start/next"
    assert idle_worker == []
    logged = _failures(env["db"])[-1]
    assert logged["http_status"] == 403 and logged["operation"] == "start acquisition"


def test_unexpected_error_returns_safe_specific_message(client, env, idle_worker, monkeypatch):
    async def crash(self):
        raise RuntimeError(
            "insert failed for owner@business.example with token=abcdef1234567890 "
            "at /Users/someone/private/sellbird.db")

    monkeypatch.setattr(AcquisitionEngine, "start_next", crash)

    response = client.post("/api/acquisition/start/next")

    assert response.status_code == 500
    body = response.json()
    assert body["error_type"] == "RuntimeError"
    assert body["message"].startswith("Could not start acquisition: RuntimeError")
    for secret in ("owner@business.example", "abcdef1234567890", "/Users/someone"):
        assert secret not in json.dumps(body)
        assert secret not in json.dumps(_failures(env["db"]))
    logged = _failures(env["db"])[-1]
    assert logged["exception"] == "RuntimeError" and logged["http_status"] == 500
    assert logged["at"]


def test_sanitize_error_masks_credentials_and_personal_data():
    text = sanitize_error(
        "Authorization: Bearer sk-live-abc123 password=hunter2 api_key: XYZ "
        "mail jane@business.example path /home/jane/x " + "q" * 40, limit=500)
    for leaked in ("sk-live-abc123", "hunter2", "XYZ", "jane@business.example",
                   "/home/jane", "q" * 40):
        assert leaked not in text
    assert len(sanitize_error("x " * 500)) <= 200


# ── A stage where every item failed is not reported as completed ──

@pytest.mark.parametrize("errors, expected", [(3, "failed"), (1, "completed")])
def test_stage_outcome_reflects_item_failures(env, monkeypatch, errors, expected):
    from sellbird.config import EnvConfig, load_config

    async def scenario():
        state = StateManager(db_path=str(env["db"]))
        engine = AcquisitionEngine(state, load_config(str(dash._resolve_config_file())),
                                   EnvConfig())

        async def stage(self, job, checkpoint):
            await checkpoint(3, 3, errors=errors)
            return {}

        monkeypatch.setattr(AcquisitionEngine, "_run_stage", stage)
        job = await engine.start_next()
        await engine.run(job["job_id"])
        return await engine.status()

    status = asyncio.run(scenario())
    assert status["status"] == expected
    if expected == "failed":
        assert "All 3 items" in status["error"]
