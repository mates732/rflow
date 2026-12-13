"""Compose must preserve atomic saves without exposing the dashboard."""
import importlib.util
import os
import sqlite3
import sys
from types import SimpleNamespace

import pytest
import yaml

from rflow.paths import PROJECT_ROOT
from rflow.state import MIGRATIONS


def service():
    config = yaml.safe_load((PROJECT_ROOT / "docker-compose.yml").read_text())
    return config["services"]["rflow"]


def test_production_compose_keeps_dashboard_private_behind_tls_proxy():
    config = yaml.safe_load(
        (PROJECT_ROOT / "docker-compose.production.yml").read_text()
    )
    app = config["services"]["rflow-dashboard"]
    proxy = config["services"]["caddy"]

    assert app["image"] == "${RFLOW_IMAGE:?Set RFLOW_IMAGE to a unique release tag}"
    assert app.get("ports") is None
    assert app["network_mode"] == "host"
    assert app["user"] == "1000:1000"
    assert app["read_only"] is True
    assert app["secrets"] == ["rflow-env"]
    assert app["environment"]["RFLOW_SQLITE_PATH"] == "${RFLOW_SQLITE_PATH:-}"
    assert app["group_add"] == ["${RFLOW_SECRET_GID:-2000}"]
    assert config["secrets"]["rflow-env"]["file"] == (
        "${RFLOW_SECRET_ENV_FILE:-/etc/rflow/secrets/rflow.env}"
    )
    assert app["entrypoint"] == [
        "python", "/usr/local/bin/rflow-entrypoint.py",
    ]
    data_mount = next(
        mount for mount in app["volumes"]
        if isinstance(mount, dict) and mount.get("target") == "/app/data"
    )
    assert data_mount["type"] == "bind"
    assert data_mount["source"] == "/opt/rflow/data"
    assert data_mount["bind"]["create_host_path"] is False
    assert "dashboard-state" not in config.get("volumes", {})
    assert proxy["network_mode"] == "host"
    assert proxy.get("ports") is None
    caddyfile = (PROJECT_ROOT / "deploy" / "rflow" / "Caddyfile").read_text()
    assert "reverse_proxy 127.0.0.1:5555" in caddyfile
    assert "header_up Host 127.0.0.1:5555" in caddyfile
    assert "header_up Origin http://127.0.0.1:5555" in caddyfile
    assert "Sec-Fetch-Site" not in caddyfile
    assert "env_file" not in app
    assert (
        PROJECT_ROOT / "deploy" / "rflow" / "Caddyfile"
    ).is_file()
    assert (
        PROJECT_ROOT / "deploy" / "rflow" / "entrypoint.py"
    ).is_file()


def test_production_entrypoint_loads_mounted_secrets_without_printing_them(
    tmp_path, monkeypatch,
):
    source = PROJECT_ROOT / "deploy" / "rflow" / "entrypoint.py"
    spec = importlib.util.spec_from_file_location("rflow_test_entrypoint", source)
    assert spec and spec.loader
    entrypoint = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entrypoint)
    secret_file = tmp_path / "synthetic.env"
    secret_file.write_text(
        "RFLOW_DATABASE_URL=postgresql://test@localhost/rflow\n"
        "RFLOW_AUTHORIZER_DATABASE_URL=postgresql://test@localhost/rflow\n"
        "TELEGRAM_BOT_TOKEN=123456:abcdefghijklmnopqrst\n"
        "TELEGRAM_CHAT_ID=123456\n"
        "TELEGRAM_ALLOWED_CHAT_IDS=123456\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(entrypoint, "SECRET_ENV_FILE", secret_file)
    monkeypatch.setattr(entrypoint, "_validate_production_mail", lambda: None)
    monkeypatch.setenv("RFLOW_ENV", "production")
    for key in entrypoint.PRODUCTION_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(sys, "argv", ["entrypoint.py", "rflow", "dashboard"])
    executed = []
    monkeypatch.setattr(
        entrypoint.os,
        "execvpe",
        lambda executable, arguments, environment: executed.append(
            (executable, arguments, environment.copy())
        ),
    )

    try:
        entrypoint.main()
        assert len(executed) == 1
        assert executed[0][0:2] == ("rflow", ["rflow", "dashboard"])
        assert executed[0][2]["TELEGRAM_CHAT_ID"] == "123456"
    finally:
        for key in entrypoint.PRODUCTION_KEYS:
            os.environ.pop(key, None)


def test_production_entrypoint_accepts_explicit_current_sqlite_schema(
    tmp_path, monkeypatch,
):
    source = PROJECT_ROOT / "deploy" / "rflow" / "entrypoint.py"
    spec = importlib.util.spec_from_file_location("rflow_sqlite_entrypoint", source)
    assert spec and spec.loader
    entrypoint = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entrypoint)

    home = tmp_path / "home"
    database = home / "data" / "rflow.db"
    database.parent.mkdir(parents=True)
    with sqlite3.connect(database) as connection:
        connection.execute(f"PRAGMA user_version={len(MIGRATIONS)}")

    secret_file = tmp_path / "synthetic.env"
    secret_file.write_text(
        "TELEGRAM_BOT_TOKEN=synthetic-token\n"
        "TELEGRAM_CHAT_ID=123456\n"
        "TELEGRAM_ALLOWED_CHAT_IDS=123456\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(entrypoint, "SECRET_ENV_FILE", secret_file)
    monkeypatch.setattr(entrypoint, "_validate_production_mail", lambda: None)
    monkeypatch.setenv("RFLOW_ENV", "production")
    monkeypatch.setenv("RFLOW_HOME", str(home))
    monkeypatch.setenv("RFLOW_SQLITE_PATH", str(database))
    monkeypatch.delenv("RFLOW_DATABASE_URL", raising=False)
    monkeypatch.delenv("RFLOW_AUTHORIZER_DATABASE_URL", raising=False)
    for key in entrypoint.PRODUCTION_COMMON_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(sys, "argv", ["entrypoint.py", "python", "-c", "pass"])
    executed = []
    monkeypatch.setattr(
        entrypoint.os,
        "execvpe",
        lambda executable, arguments, environment: executed.append(
            (executable, arguments, environment.copy())
        ),
    )

    entrypoint.main()

    assert len(executed) == 1
    assert executed[0][0:2] == ("python", ["python", "-c", "pass"])
    assert "RFLOW_DATABASE_URL" not in executed[0][2]


def test_production_entrypoint_rejects_sqlite_schema_mismatch(tmp_path, monkeypatch):
    source = PROJECT_ROOT / "deploy" / "rflow" / "entrypoint.py"
    spec = importlib.util.spec_from_file_location("rflow_stale_sqlite_entrypoint", source)
    assert spec and spec.loader
    entrypoint = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entrypoint)

    home = tmp_path / "home"
    database = home / "data" / "rflow.db"
    database.parent.mkdir(parents=True)
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA user_version=51")
    monkeypatch.setenv("RFLOW_HOME", str(home))
    monkeypatch.setenv("RFLOW_SQLITE_PATH", str(database))

    with pytest.raises(
        SystemExit, match=f"must be v{len(MIGRATIONS)}"
    ):
        entrypoint._validate_production_sqlite()


def test_secret_stager_filters_values_and_refuses_overwrite(tmp_path, capsys):
    from scripts.stage_runtime_secrets import stage_runtime_secrets

    source = tmp_path / "source.env"
    destination_dir = tmp_path / "secrets"
    destination_dir.mkdir()
    destination = destination_dir / "rflow.env"
    source.write_text(
        "TELEGRAM_BOT_TOKEN=synthetic-token\n"
        "TELEGRAM_CHAT_ID=123456\n"
        "TELEGRAM_ALLOWED_CHAT_IDS=123456\n"
        "SMTP_HOST=smtp.example.test\n"
        "SMTP_PORT=465\n"
        "SMTP_USERNAME=sender@example.test\n"
        "SMTP_PASSWORD=synthetic-smtp-secret\n"
        "IMAP_HOST=imap.example.test\n"
        "IMAP_PORT=993\n"
        "IMAP_USERNAME=sender@example.test\n"
        "IMAP_PASSWORD=synthetic-imap-secret\n"
        "SUPABASE_SERVICE_ROLE_KEY=must-not-be-copied\n",
        encoding="utf-8",
    )

    count = stage_runtime_secrets(
        source, destination, "sqlite",
        owner_uid=os.getuid(), group_id=os.getgid(),
    )
    staged = destination.read_text(encoding="utf-8")
    assert count == 11
    assert destination.stat().st_mode & 0o777 == 0o440
    assert "SMTP_PASSWORD=" in staged and "IMAP_PASSWORD=" in staged
    assert "SUPABASE_SERVICE_ROLE_KEY" not in staged
    assert "must-not-be-copied" not in staged
    assert "synthetic-smtp-secret" not in capsys.readouterr().out

    with pytest.raises(FileExistsError, match="overwrite"):
        stage_runtime_secrets(
            source, destination, "sqlite",
            owner_uid=os.getuid(), group_id=os.getgid(),
        )


def test_enabled_smtp_requires_credentials_but_disabled_mail_does_not():
    source = PROJECT_ROOT / "deploy" / "rflow" / "entrypoint.py"
    spec = importlib.util.spec_from_file_location("rflow_mail_entrypoint", source)
    assert spec and spec.loader
    entrypoint = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entrypoint)
    env = SimpleNamespace(
        smtp_host="", smtp_username="", smtp_password="",
        imap_host="", imap_username="", imap_password="",
    )

    assert entrypoint.mail_configuration_problem(
        SimpleNamespace(enabled=False, provider="smtp"), env,
    ) is None
    assert entrypoint.mail_configuration_problem(
        SimpleNamespace(enabled=True, provider="smtp"), env,
    ) == "missing required keys: SMTP_HOST, SMTP_USERNAME, SMTP_PASSWORD"
    env.smtp_host = "smtp.example.test"
    env.smtp_username = "sender@example.test"
    env.smtp_password = "fixture-secret"
    assert entrypoint.mail_configuration_problem(
        SimpleNamespace(enabled=True, provider="smtp"), env,
    ) is None
    env.smtp_port = 70000
    assert entrypoint.mail_configuration_problem(
        SimpleNamespace(enabled=True, provider="smtp"), env,
    ) == "SMTP_PORT must be a valid TCP port"


def test_compose_preserves_loopback_and_uses_dashboard():
    config = service()
    assert config["network_mode"] == "host"
    assert not config.get("ports")
    assert config["command"] == ["python", "-m", "rflow.cli", "dashboard"]
    assert config["init"] is True
    # Credentials edited through setup/dashboard must not be masked by an
    # environment snapshot captured when the container was created.
    assert "env_file" not in config


def test_compose_mounts_directory_for_atomic_saves():
    mounts = service()["volumes"]
    root = next(mount for mount in mounts if mount["target"] == "/app")
    assert root["type"] == "bind" and root["source"] == "."
    assert root["bind"]["create_host_path"] is False
    assert not root.get("read_only", False)
    # Nested single-file mounts would prevent os.replace for these files.
    assert not any(mount["target"].startswith("/app/") for mount in mounts)


def test_setup_and_atomic_training_saves_survive_reloading(tmp_path, monkeypatch):
    from rflow import dashboard, setup
    from rflow.config import load_config
    from rflow.trainer import write_trained_config

    base = tmp_path / "rflow.yaml"
    base.write_text((PROJECT_ROOT / "tests" / "fixtures" / "rflow.yaml").read_text())
    env = tmp_path / ".env"
    env.write_text("SERPER_API_KEY=fixture_original\n")
    monkeypatch.setattr(setup, "CONFIG_FILE", base)
    monkeypatch.setattr(setup, "ENV_FILE", env)
    monkeypatch.setattr(dashboard, "ENV_FILE", env)
    wizard = setup.SetupWizard()
    wizard.env_vars = {"SERPER_API_KEY": "fixture_setup"}
    wizard.config = {"usage": {"max_daily_claude_percent": 7}}
    wizard._write_env()
    wizard._write_config()
    assert wizard.config_saved
    dashboard._write_env_file({"SERPER_API_KEY": "fixture_dashboard"})
    learned = yaml.safe_load(base.read_text())
    learned["product"]["name"] = "Fixture Product"
    local = tmp_path / "rflow.local.yaml"
    write_trained_config(learned, local)
    learned["product"]["name"] = "Fixture Updated"
    write_trained_config(learned, local)
    assert load_config(str(local)).product.name == "Fixture Updated"
    assert load_config(str(local)).usage.max_daily_claude_percent == 7
    assert "SERPER_API_KEY=fixture_dashboard" in env.read_text()
