"""Shared test setup.

Brain's Claude path checks the installed CLI's ``--help`` before sending a
prompt (rflow/claude_runtime.py). Unit tests stub the subprocess itself, so
they also get a stand-in CLI here: found as plain ``claude``, with a help
text listing every isolation flag. Tests of the check itself override these,
and ``@pytest.mark.real_claude_cli`` tests use the real installed CLI. This
lives in tests/ only; the shipped package has no way to skip the check.
"""

import os
from pathlib import Path

# An exported RFLOW_HOME (manual checks) must not move the home that
# rflow.paths resolves at import, so drop it before any rflow import.
# Tests that need it pass env= to resolve_home or use monkeypatch.
os.environ.pop("RFLOW_HOME", None)

import pytest
import pytest_asyncio

from rflow import claude_runtime

FAKE_HELP = "\n".join(f"  {flag} <value>   test" for flag in claude_runtime.REQUIRED_FLAGS)


@pytest.fixture
def brain():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    return SimpleNamespace(
        load_skills_for_agent=lambda _: {},
        load_prompt=lambda *_a, **_k: "",
        think_json=AsyncMock(return_value={
            "subject": "Example", "body": "Hi there, Example."
        }),
        preflight=AsyncMock(return_value=""),
        is_within_budget=AsyncMock(return_value=True),
    )


@pytest.fixture
def fake_mail(monkeypatch):
    from types import SimpleNamespace
    from rflow.integrations.smtp_mail import SmtpImapProvider

    mail = SimpleNamespace(inbound=[], sent=[], ack=[], fail=False)

    async def replies(provider, *args, **kwargs):
        if mail.fail:
            raise OSError("mock IMAP outage")
        provider.reply_batch_complete = True
        return list(mail.inbound)

    async def acknowledge(provider, uid):
        mail.ack.append(uid)

    async def smtp(message, **kwargs):
        mail.sent.append(message)
        return {}, "mock accepted"

    monkeypatch.setattr(SmtpImapProvider, "get_replies", replies)
    monkeypatch.setattr(SmtpImapProvider, "acknowledge_reply", acknowledge)
    monkeypatch.setattr("aiosmtplib.send", smtp)
    monkeypatch.setattr("rflow.main.in_quiet_hours", lambda _: False)
    return mail


async def approve_fictional_source_knowledge(state, root, monkeypatch):
    """Stage and individually approve fictional product knowledge for writer tests."""
    from rflow import workspace_home
    from rflow.knowledge_ingest import (
        preview_knowledge_sources,
        stage_knowledge_candidates,
    )
    from rflow.workspace_home import Home

    source = root / "docs" / "SOURCE_OF_TRUTH.md"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(
        "---\napproval_status: pending_human_review\nverification_status: unverified\n---\n"
        "# Knowledge review\n\n"
        "## Product information\n\n"
        "### Fictional service — produkt nabízený zákazníkům\n\n"
        "Confirmed information: the fictional service offers individually designed "
        "virtual assistants.\n",
        encoding="utf-8",
    )
    home = Home.for_root(root)
    monkeypatch.setattr(workspace_home, "default_home", lambda: home)
    candidates = [
        item for item in preview_knowledge_sources(root)["candidates"]
        if item["source_path"] == "docs/SOURCE_OF_TRUTH.md"
        and "individually designed virtual assistants" in item["content"]
    ]
    assert len(candidates) == 1
    await stage_knowledge_candidates(
        state, [item["candidate_id"] for item in candidates], root,
    )
    [entry] = [
        item for item in await state.list_knowledge_entries()
        if item["source_path"] == "docs/SOURCE_OF_TRUTH.md"
        and "individually designed virtual assistants" in item["content"]
    ]
    assert entry["approved"] == 0
    assert await state.review_knowledge_entry(
        entry["id"], "approved", verification_status="operator_verified",
    )


@pytest_asyncio.fixture
async def approved_product_knowledge(state, tmp_path, monkeypatch):
    await approve_fictional_source_knowledge(
        state, tmp_path / "approved-source-home", monkeypatch,
    )


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "real_claude_cli: runs the installed Claude CLI (no stand-in)")
    config.addinivalue_line(
        "markers", "integration: requires explicitly configured external services")


@pytest.fixture(autouse=True)
def _private_dashboard_token(tmp_path_factory):
    """Never create or read the checkout's real data/dashboard-token."""
    import rflow.dashboard as dash

    dash.token_store.configure(tmp_path_factory.mktemp("token") / "dashboard-token")
    yield
    dash.token_store.configure(dash.TOKEN_FILE)


@pytest.fixture(autouse=True)
def _isolated_operator_config(monkeypatch, request, tmp_path):
    """Never let an ignored local operator config change test behavior."""
    import dotenv

    original_load_dotenv = dotenv.load_dotenv

    def isolated_load_dotenv(dotenv_path=None, *args, **kwargs):
        path = (
            Path.cwd() / ".env"
            if dotenv_path is None
            else Path(dotenv_path)
        ).resolve()
        if not path.is_relative_to(tmp_path.resolve()):
            return False
        return original_load_dotenv(path, *args, **kwargs)

    monkeypatch.setattr(dotenv, "load_dotenv", isolated_load_dotenv)
    monkeypatch.setattr("dotenv.main.load_dotenv", isolated_load_dotenv)
    from rflow import dashboard
    monkeypatch.setattr(dashboard, "load_dotenv", isolated_load_dotenv)
    import rflow.config as config_module
    monkeypatch.setattr(config_module, "load_dotenv", isolated_load_dotenv)
    import sys
    trainer_module = sys.modules.get("rflow.trainer")
    if trainer_module is not None:
        monkeypatch.setattr(trainer_module, "load_dotenv", isolated_load_dotenv)

    if request.module.__name__.endswith("test_home"):
        yield
        return

    fixture_config = os.path.join(os.path.dirname(__file__), "fixtures", "rflow.yaml")
    find_config_file = config_module._find_config_file

    def isolated_config_path():
        from rflow.workspace_home import current_home

        if current_home().config_file is not None:
            return find_config_file()
        return fixture_config

    monkeypatch.setattr(config_module, "_find_config_file", isolated_config_path)
    yield


@pytest.fixture(autouse=True)
def _isolated_state_databases(monkeypatch, tmp_path, request):
    """Keep global state lookups inside each test's disposable directory."""
    sensitive_env = {
        "RFLOW_DATABASE_URL", "RFLOW_AUTHORIZER_DATABASE_URL",
        "RFLOW_DB_PATH", "RFLOW_LEDGER_DB_PATH", "RFLOW_DB",
        "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "RFLOW_ENV",
        "INSTANTLY_API_KEY", "DATAFORSEO_LOGIN", "DATAFORSEO_PASSWORD",
        "LINKEDIN_EMAIL", "LINKEDIN_PASSWORD", "HUNTER_API_KEY",
        "SERPER_API_KEY", "SCAVIO_API_KEY", "TINYFISH_API_KEY",
        "REOON_API_KEY", "ZEROBOUNCE_API_KEY", "GMAIL_CLIENT_ID",
        "GMAIL_CLIENT_SECRET", "SMTP_HOST", "SMTP_PORT", "SMTP_USERNAME",
        "SMTP_PASSWORD", "IMAP_HOST", "IMAP_PORT", "IMAP_USERNAME",
        "IMAP_PASSWORD", "M365_CLIENT_ID", "M365_TENANT_ID",
        "PRECLEARED_API_KEY", "CLOUDFLARE_ACCOUNT_ID",
        "CLOUDFLARE_API_TOKEN", "CODEX_HOME", "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY", "RUN_ISOLATED_POSTGRES",
        "RFLOW_CLAUDE_CLI_TESTS", "RFLOW_CODEX_CLI_TESTS",
        "RFLOW_PACKAGE_TESTS",
    }
    for key in sensitive_env:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RFLOW_TEST_ROOT", str(tmp_path.resolve()))
    if request.module.__name__.endswith("test_workspace_home"):
        yield
        return
    import rflow.state as state_module
    from rflow import dashboard

    database = tmp_path / "data" / "rflow.db"
    monkeypatch.setattr(dashboard, "ENV_FILE", tmp_path / "isolated.env")
    monkeypatch.setattr(state_module, "DB_PATH", database)
    monkeypatch.setattr(dashboard, "DB_PATH", database)
    yield


@pytest.fixture(autouse=True)
def _stand_in_claude_cli(request, monkeypatch):
    claude_runtime.clear_cache()
    if request.node.get_closest_marker("real_claude_cli"):
        yield
        claude_runtime.clear_cache()
        return
    monkeypatch.setattr(claude_runtime, "find_claude", lambda env=None: "claude")
    monkeypatch.setattr(claude_runtime, "_probe_help", lambda exe: FAKE_HELP)
    yield
    claude_runtime.clear_cache()


import rflow.humanize


@pytest.fixture(autouse=True)
def _no_installed_humanizer(monkeypatch, tmp_path):
    """Tests never pick up the operator's real ~/.claude Humanizer skill."""
    monkeypatch.setattr(rflow.humanize, "SKILL_PATH", tmp_path / "no-humanizer.md")


# Every CLI command seeds the home folder first (rflow.home). Tests that
# call cli.main() would create the checkout's data/, so seeding is a no-op
# here; tests of seeding itself call the real function.
@pytest.fixture(autouse=True)
def _no_home_seeding(monkeypatch):
    import rflow.home

    monkeypatch.setattr(rflow.home, "seed_home", lambda home, source: [])
