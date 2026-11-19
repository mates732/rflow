"""Compose must preserve atomic saves without exposing the dashboard."""
import importlib.util
import os
import sys

import yaml

from sellbird.paths import PROJECT_ROOT


def service():
    config = yaml.safe_load((PROJECT_ROOT / "docker-compose.yml").read_text())
    return config["services"]["sellbird"]


def test_production_compose_keeps_dashboard_private_behind_tls_proxy():
    config = yaml.safe_load(
        (PROJECT_ROOT / "docker-compose.production.yml").read_text()
    )
    app = config["services"]["sellbird"]
    proxy = config["services"]["caddy"]

    assert app.get("ports") is None
    assert app["network_mode"] == "host"
    assert app["user"] == "1000:1000"
    assert app["read_only"] is True
    assert app["secrets"] == ["sellbird-env"]
    assert app["entrypoint"] == [
        "python", "/usr/local/bin/rflow-entrypoint.py",
    ]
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
        "SELLBIRD_DATABASE_URL=postgresql://test@localhost/rflow\n"
        "SELLBIRD_AUTHORIZER_DATABASE_URL=postgresql://test@localhost/rflow\n"
        "TELEGRAM_BOT_TOKEN=123456:abcdefghijklmnopqrst\n"
        "TELEGRAM_CHAT_ID=123456\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(entrypoint, "SECRET_ENV_FILE", secret_file)
    monkeypatch.setenv("SELLBIRD_ENV", "production")
    for key in entrypoint.PRODUCTION_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(sys, "argv", ["entrypoint.py", "sellbird", "dashboard"])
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
        assert executed[0][0:2] == ("sellbird", ["sellbird", "dashboard"])
        assert executed[0][2]["TELEGRAM_CHAT_ID"] == "123456"
    finally:
        for key in entrypoint.PRODUCTION_KEYS:
            os.environ.pop(key, None)


def test_compose_preserves_loopback_and_uses_dashboard():
    config = service()
    assert config["network_mode"] == "host"
    assert not config.get("ports")
    assert config["command"] == ["python", "-m", "sellbird.cli", "dashboard"]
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
    from sellbird import dashboard, setup
    from sellbird.config import load_config
    from sellbird.trainer import write_trained_config

    base = tmp_path / "sellbird.yaml"
    base.write_text((PROJECT_ROOT / "tests" / "fixtures" / "sellbird.yaml").read_text())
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
    local = tmp_path / "sellbird.local.yaml"
    write_trained_config(learned, local)
    learned["product"]["name"] = "Fixture Updated"
    write_trained_config(learned, local)
    assert load_config(str(local)).product.name == "Fixture Updated"
    assert load_config(str(local)).usage.max_daily_claude_percent == 7
    assert "SERPER_API_KEY=fixture_dashboard" in env.read_text()
