"""Sellbird Dashboard — local web UI to set up, control, and monitor Sellbird."""

import asyncio
import hashlib
import ipaddress
import json
import logging
import math
import os
import shutil
import signal
import sqlite3
import socket
import stat
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path

import aiosqlite
import yaml
from dotenv import load_dotenv
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
)
from starlette.middleware import Middleware
from starlette.routing import Mount

logger = logging.getLogger("sellbird.dashboard")

from sellbird import (
    agent_policy,
    storage,
)
from sellbird import dashboard_auth as auth
from sellbird.paths import PACKAGE_ROOT, PROJECT_ROOT, is_checkout
from sellbird.textio import read_user_text
from sellbird.workspace_home import NotOnHosted, use_home

DB_PATH = PROJECT_ROOT / "data" / "sellbird.db"
ENV_FILE = PROJECT_ROOT / ".env"
CONFIG_FILE = PROJECT_ROOT / "sellbird.yaml"
TOKEN_FILE = PROJECT_ROOT / "data" / "dashboard-token"
AGENT_TOKEN_FILE = PROJECT_ROOT / "data" / "agent-token"


def _resolve_config_file() -> Path:
    """sellbird.local.yaml wins when present — same resolution as config.py's
    loader, so the dashboard doesn't judge setup complete against the
    tracked sellbird.yaml template while the real trained config sits in the
    gitignored local override."""
    from sellbird.config import ConfigFileNotFoundError, _find_config_file
    try:
        return Path(_find_config_file())
    except ConfigFileNotFoundError:
        return CONFIG_FILE


def _require_dashboard_user(request: Request) -> JSONResponse | None:
    if getattr(request.state, "principal", None) != "user":
        return JSONResponse(
            {"success": False, "message": "Only the primary operator may make this decision."},
            status_code=403,
        )
    return None

# No /docs, /redoc or /openapi.json: the API is for this UI only, and every
# route except the static shell needs the token (see dashboard_auth).
app = FastAPI(title="Sellbird Dashboard", docs_url=None, redoc_url=None, openapi_url=None)
token_store = auth.TokenStore(TOKEN_FILE)
agent_token_store = auth.TokenStore(AGENT_TOKEN_FILE)
# Innermost first: the guard (added next) sets the principal before this runs.
app.add_middleware(agent_policy.AgentPolicy)
app.add_middleware(auth.DashboardGuard, store=token_store, agent_store=agent_token_store)


class home_middleware:
    """A request runs in its app's home (``app.state.home``, see build_app).

    Pure ASGI, so the ContextVar set here is seen by everything inside it:
    the guard, async handlers and the sync handlers Starlette runs in its
    threadpool. An app with no ``state.home`` sets nothing, and the default
    home (the module globals) applies, which is every self-hosted install."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        home = None
        if scope["type"] in ("http", "websocket"):
            home = getattr(getattr(scope.get("app"), "state", None), "home", None)
        if home is None:
            await self.app(scope, receive, send)
            return
        with use_home(home):
            await self.app(scope, receive, send)


# Added last, so it is the outermost middleware.
app.add_middleware(home_middleware)


@app.exception_handler(NotOnHosted)
async def _not_on_hosted(request: Request, exc: NotOnHosted):
    return JSONResponse(exc.payload, status_code=409)

_acquisition_task: asyncio.Task | None = None
_acquisition_report: dict | None = None
_env_lock = asyncio.Lock()


# ── Helpers ──


async def query_db(sql: str, params: tuple = ()) -> list[dict]:
    """Run a query and return results as list of dicts.

    Local SQLite retains its empty-install fallback. Production PostgreSQL
    errors propagate instead of becoming success-shaped empty results.
    """
    locator = _database_locator()
    if not storage.exists(locator):
        return []
    if storage.manages_schema(locator):
        async with storage.connect(locator) as db:
            async with db.execute(sql, params) as cursor:
                return [dict(row) for row in await cursor.fetchall()]
    try:
        async with storage.connect(locator) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(sql, params) as cursor:
                rows = await cursor.fetchall()
                return [dict(r) for r in rows]
    except (ValueError, TypeError, OSError) as e:
        if storage.manages_schema(locator):
            raise
        logger.warning("query_db failed (%s): %s", sql.split(None, 4)[:4], e)
        return []


def _database_locator() -> str:
    load_dotenv(str(ENV_FILE), override=False)
    return storage.database_locator(DB_PATH)


@app.on_event("startup")
async def _check_managed_database():
    locator = _database_locator()
    if os.environ.get("SELLBIRD_ENV", "").strip().lower() == "production":
        from sellbird.integrations.telegram import require_telegram_config

        require_telegram_config()
    if storage.manages_schema(locator):
        await _state().init_db()


@app.get("/healthz")
async def health_check():
    """Container readiness: confirm the configured database accepts a query."""
    locator = _database_locator()
    if not storage.exists(locator):
        return JSONResponse(
            {"status": "unavailable", "database": "unavailable"}, status_code=503,
        )
    try:
        async with storage.connect(locator) as db:
            await (await db.execute("SELECT 1")).fetchone()
    except (sqlite3.Error, OSError) as exc:
        logger.error("Readiness check failed (%s)", type(exc).__name__)
        return JSONResponse(
            {"status": "unavailable", "database": "unavailable"}, status_code=503,
        )
    return {"status": "ok", "database": "ok"}


def _mask_key(key: str) -> str:
    """Mask an API key for display: show first 4 and last 4 chars."""
    if not key or len(key) < 10:
        return "****" if key else ""
    return key[:4] + "****" + key[-4:]


def _read_env_file() -> dict[str, str]:
    """Read .env file and return as dict."""
    env_vars = {}
    if ENV_FILE.exists():
        for line in read_user_text(ENV_FILE).splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                env_vars[key.strip()] = value.strip()
    return env_vars


def _env_key(line: str) -> str:
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        return ""
    key = stripped.partition("=")[0].strip()
    if key.startswith("export "):
        key = key[len("export "):].strip()
    return key


def _write_env_file(updates: dict[str, str]):
    """Set keys in .env, keeping every other line (comments, order, other
    keys) as it was.

    Written to a private temporary file in the same directory and swapped
    in atomically, so a crash never leaves a half-written .env and the
    credentials are never readable by other users, even for a moment: the
    result is owner-only (0600 on POSIX) whether .env existed or not. A
    symlinked .env is refused rather than replaced or followed.
    """
    if ENV_FILE.is_symlink():
        raise OSError(f"{ENV_FILE} is a symbolic link; edit it by hand.")
    if ENV_FILE.exists() and not ENV_FILE.is_file():
        raise OSError(f"{ENV_FILE} is not a regular file.")
    lines = (read_user_text(ENV_FILE).splitlines()
             if ENV_FILE.exists() else [])

    out, written = [], set()
    for line in lines:
        key = _env_key(line)
        if key in updates:
            if key in written:
                continue  # a later duplicate would override the new value
            out.append(f"{key}={updates[key]}")
            written.add(key)
        else:
            out.append(line)
    out += [f"{k}={v}" for k, v in updates.items() if k not in written]

    fd, tmp = tempfile.mkstemp(prefix=".env.", suffix=".tmp", dir=str(ENV_FILE.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            if os.name != "nt":
                os.fchmod(f.fileno(), stat.S_IRUSR | stat.S_IWUSR)
            f.write("\n".join(out) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, ENV_FILE)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    load_dotenv(str(ENV_FILE), override=True)


# ── Setup Status ──


@app.get("/api/setup-status")
async def get_setup_status():
    """Check what's configured and what still needs setup."""
    checks = []

    # 1. Venv
    checks.append({
        "id": "venv", "label": "Python virtual environment",
        # An installed app (pipx) has no checkout venv to make.
        "done": (not is_checkout(PACKAGE_ROOT)) or (PACKAGE_ROOT / ".venv").is_dir(),
        "required": True,
        "help": "Run: python3 -m venv .venv && source .venv/bin/activate && pip install -e .",
    })

    # 2. Env file
    env_vars = _read_env_file()
    env_exists = ENV_FILE.exists() and bool(env_vars)
    checks.append({
        "id": "env_file", "label": "Environment file (.env)",
        "done": env_exists,
        "required": True,
        "help": "Go to the Settings tab to enter your API keys.",
    })

    # 3. Email provider configured (matches channels.email.provider)
    provider = _current_provider()

    def _has(*keys):
        return all((env_vars.get(k, "") or os.getenv(k, "")).strip() for k in keys)

    if provider == "gmail":
        provider_done = _has("GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET") and \
            (PROJECT_ROOT / "data" / "gmail_token.json").is_file()
        provider_help = ("Add your Google OAuth client ID and secret in Settings, then sign "
                         "in on the Inboxes tab (or run 'sellbird gmail auth').")
    elif provider == "microsoft":
        provider_done = _has("M365_CLIENT_ID") and \
            (PROJECT_ROOT / "data" / "m365_token.json").is_file()
        provider_help = ("Add your Microsoft 365 client and tenant IDs in Settings, then sign "
                         "in on the Inboxes tab (or run 'sellbird microsoft auth').")
    elif provider == "smtp":
        provider_done = _has("SMTP_HOST", "SMTP_USERNAME", "SMTP_PASSWORD")
        provider_help = "Enter your SMTP host, username, and password in Settings."
    else:
        instantly_key = env_vars.get("INSTANTLY_API_KEY", "") or os.getenv("INSTANTLY_API_KEY", "")
        provider_done = bool(instantly_key) and instantly_key != "your_instantly_api_key_here"
        provider_help = "Enter your Instantly API key in Settings."
    checks.append({
        "id": "email_provider", "label": f"Email provider configured ({provider})",
        "done": provider_done,
        "required": True,
        "help": provider_help,
    })

    # 4. Email verification (needed for addresses to be sendable, not 'guess')
    verifier_set = _has("REOON_API_KEY") or _has("ZEROBOUNCE_API_KEY") or _has("HUNTER_API_KEY")
    checks.append({
        "id": "verifier", "label": "Email verification key",
        "done": verifier_set,
        "required": True,
        "help": "Add a Reoon (free 600/mo), ZeroBounce, or Hunter key in Settings — "
                "without one, found emails stay 'guess' and are never sent.",
    })

    # 5. Config valid
    config_valid = False
    config_path = _resolve_config_file()
    if config_path.exists():
        try:
            cfg = yaml.safe_load(read_user_text(config_path))
            company = cfg.get("persona", {}).get("company", "")
            product = cfg.get("product", {}).get("name", "")
            config_valid = company not in ("Your Company", "") and product not in ("Your Product", "")
        except (ValueError, TypeError, OSError):
            pass
    checks.append({
        "id": "config", "label": f"Sellbird configured ({config_path.name})",
        "done": config_valid,
        "required": True,
        "help": "Train Sellbird on your product. Use the trainer or set up manually through Claude.",
    })

    # 6. Product trained
    product_trained = (PROJECT_ROOT / "skills" / "product_knowledge.md").exists()
    checks.append({
        "id": "product_trained", "label": "Product knowledge trained",
        "done": product_trained,
        "required": True,
        "help": "Run: sellbird train https://yourwebsite.com (or set up through Claude).",
    })

    # 7. LinkedIn (optional)
    linkedin_email = env_vars.get("LINKEDIN_EMAIL", "") or os.getenv("LINKEDIN_EMAIL", "")
    linkedin_pass = env_vars.get("LINKEDIN_PASSWORD", "") or os.getenv("LINKEDIN_PASSWORD", "")
    checks.append({
        "id": "linkedin", "label": "LinkedIn credentials",
        "done": bool(linkedin_email) and bool(linkedin_pass),
        "required": False,
        "help": "Optional. Enter your LinkedIn credentials in Settings to enable LinkedIn prospecting.",
    })

    # 8. Cloudflare (optional)
    cf_id = env_vars.get("CLOUDFLARE_ACCOUNT_ID", "") or os.getenv("CLOUDFLARE_ACCOUNT_ID", "")
    cf_token = env_vars.get("CLOUDFLARE_API_TOKEN", "") or os.getenv("CLOUDFLARE_API_TOKEN", "")
    checks.append({
        "id": "cloudflare", "label": "Cloudflare deep crawling",
        "done": bool(cf_id) and bool(cf_token),
        "required": False,
        "help": "Optional. For JavaScript-rendered website crawling during training.",
    })

    # 9. Warmup service: TrulyInbox connected, or another service the user named
    from sellbird.integrations import trulyinbox as ti
    try:
        state = _state()
        await state.init_db()
        choice = await ti.get_choice(state)
    except (ValueError, TypeError):
        choice = ""
    if _has("TRULYINBOX_API_KEY"):
        choice = "connected"
    checks.append({
        "id": "warmup_service",
        "label": {"connected": "Warmup: TrulyInbox connected",
                  "other": "Warmup: your own warmup service"}.get(choice, "Warm up your mailbox"),
        "done": bool(choice),
        # Instantly warms its own accounts, so there it's a suggestion, not a step.
        "required": provider != "instantly",
        "help": ("A new mailbox needs 2-4 weeks of warmup before cold email, and warmup "
                 "keeps it out of spam after that. We recommend TrulyInbox: connect it and "
                 "Sellbird shows whether your mailbox is warmed."),
        "link": ti.AFFILIATE_URL,
    })

    required_checks = [c for c in checks if c["required"]]
    completed_required = sum(1 for c in required_checks if c["done"])

    return {
        "checks": checks,
        "completed": completed_required,
        "total_required": len(required_checks),
        "percent": int(completed_required / len(required_checks) * 100) if required_checks else 0,
    }


# ── Settings ──


def _current_provider() -> str:
    """Read channels.email.provider from the active config (best-effort)."""
    try:
        cfg = yaml.safe_load(read_user_text(_resolve_config_file())) or {}
        return ((cfg.get("channels") or {}).get("email") or {}).get("provider", "instantly")
    except (ValueError, TypeError, OSError):
        return "instantly"


@app.get("/api/settings")
async def get_settings():
    """Get current settings — presence flags only for secrets, never raw values."""
    env_vars = _read_env_file()
    all_keys = [
        "INSTANTLY_API_KEY", "LINKEDIN_EMAIL", "LINKEDIN_PASSWORD",
        "CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN",
        "GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET",
        "SMTP_HOST", "SMTP_PORT", "SMTP_USERNAME", "SMTP_PASSWORD",
        "IMAP_HOST", "IMAP_PORT", "IMAP_USERNAME", "IMAP_PASSWORD",
        "M365_CLIENT_ID", "M365_TENANT_ID",
        "REOON_API_KEY", "ZEROBOUNCE_API_KEY", "HUNTER_API_KEY",
    ]
    for key in all_keys:
        if key not in env_vars:
            env_vars[key] = os.getenv(key, "")

    def is_set(k):
        return bool((env_vars.get(k) or "").strip())

    # Gmail is authorized once sellbird gmail auth has stored a token file.
    gmail_token = (PROJECT_ROOT / "data" / "gmail_token.json").is_file()

    return {
        "provider": _current_provider(),
        # Non-secret values echo back so fields repopulate; secrets are
        # presence-only so keys never leave the box.
        "instantly_api_key_set": is_set("INSTANTLY_API_KEY"),
        "linkedin_email": env_vars.get("LINKEDIN_EMAIL", ""),
        "linkedin_password_set": is_set("LINKEDIN_PASSWORD"),
        "cloudflare_account_id": env_vars.get("CLOUDFLARE_ACCOUNT_ID", ""),
        "cloudflare_api_token_set": is_set("CLOUDFLARE_API_TOKEN"),
        "gmail_client_id": env_vars.get("GMAIL_CLIENT_ID", ""),
        "gmail_client_secret_set": is_set("GMAIL_CLIENT_SECRET"),
        "gmail_authorized": gmail_token,
        "smtp_host": env_vars.get("SMTP_HOST", ""),
        "smtp_port": env_vars.get("SMTP_PORT", ""),
        "smtp_username": env_vars.get("SMTP_USERNAME", ""),
        "smtp_password_set": is_set("SMTP_PASSWORD"),
        "imap_host": env_vars.get("IMAP_HOST", ""),
        "imap_port": env_vars.get("IMAP_PORT", ""),
        "imap_username": env_vars.get("IMAP_USERNAME", ""),
        "imap_password_set": is_set("IMAP_PASSWORD"),
        # Microsoft 365: ids aren't secret (no client secret: Sellbird signs
        # in as a public client with PKCE); the token file means signed in.
        "m365_client_id": env_vars.get("M365_CLIENT_ID", ""),
        "m365_tenant_id": env_vars.get("M365_TENANT_ID", ""),
        "m365_authorized": (PROJECT_ROOT / "data" / "m365_token.json").is_file(),
        "reoon_api_key_set": is_set("REOON_API_KEY"),
        "zerobounce_api_key_set": is_set("ZEROBOUNCE_API_KEY"),
        "hunter_api_key_set": is_set("HUNTER_API_KEY"),
    }


@app.post("/api/settings/env")
async def save_env_settings(request: Request):
    """Save environment variables to .env file."""
    try:
        data = await request.json()
    except (ValueError, TypeError):
        return JSONResponse({"success": False, "message": "Invalid request body."}, status_code=400)
    if not isinstance(data, dict):
        return JSONResponse({"success": False, "message": "Invalid request body."}, status_code=400)
    async with _env_lock:
        updates = {}
        for key in ["INSTANTLY_API_KEY", "LINKEDIN_EMAIL", "LINKEDIN_PASSWORD",
                     "CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN",
                     "GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET",
                     "SMTP_HOST", "SMTP_PORT", "SMTP_USERNAME", "SMTP_PASSWORD",
                     "IMAP_HOST", "IMAP_PORT", "IMAP_USERNAME", "IMAP_PASSWORD",
                     "M365_CLIENT_ID", "M365_TENANT_ID",
                     "REOON_API_KEY", "ZEROBOUNCE_API_KEY", "HUNTER_API_KEY"]:
            if key in data and data[key] is not None:
                value = data[key]
                if isinstance(value, bool) or not isinstance(value, (str, int, float)):
                    return JSONResponse({"success": False, "message": f"{key} must be text."},
                                        status_code=400)
                value = str(value)
                # A port Sellbird can't parse would stop it starting at all.
                if key.endswith("_PORT") and value.strip() and not value.strip().isdigit():
                    return JSONResponse({"success": False, "message": f"{key} must be a number."},
                                        status_code=400)
                if len(value) > 4096 or "\x00" in value:
                    return JSONResponse({"success": False, "message": f"{key} is invalid."},
                                        status_code=400)
                # Strip newlines so a crafted value can't inject extra .env entries
                updates[key] = value.replace("\n", " ").replace("\r", " ").strip()
        if updates:
            try:
                _write_env_file(updates)
            except (OSError, ValueError, TypeError) as e:
                logger.warning("Failed to write .env: %s", e)
                return {"success": False, "message": "Could not write .env file."}
            # The sign-in clients take effect now, so the Inboxes tab can sign in
            # without a restart (load_dotenv never overwrites a value already set).
            for key in ("GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "M365_CLIENT_ID", "M365_TENANT_ID"):
                if key in updates:
                    os.environ[key] = updates[key]
    return {"success": True}


@app.post("/api/trulyinbox/connect")
async def trulyinbox_connect(request: Request):
    """Check a TrulyInbox key against the sending mailbox, then save it to .env."""
    from sellbird import deliverability as d
    from sellbird.integrations import trulyinbox as ti
    try:
        data = await request.json()
    except (ValueError, TypeError):
        data = None
    key = data.get("key") if isinstance(data, dict) else None
    if not isinstance(key, str) or not key.strip() or len(key) > 512:
        return JSONResponse({"success": False, "message": "Paste your TrulyInbox API key."},
                            status_code=400)
    key = key.strip()
    try:
        from sellbird.config import load_config
        config = load_config()
        address, warmup = ti.sending_address(config), config.channels.email.warmup
    except (ValueError, TypeError, OSError):
        address, warmup = "", None
    if not address:
        return JSONResponse({"success": False, "message": ti.NO_ADDRESS}, status_code=400)
    workspace = (_read_env_file().get("TRULYINBOX_WORKSPACE_ID", "")
                 or os.getenv("TRULYINBOX_WORKSPACE_ID", "")).strip()
    ti.forget_rejected(key)
    try:
        client = ti.TrulyInbox(key, workspace)
        health = await client.mailbox_health(address)
    except ti.TrulyInboxError as e:
        return JSONResponse({"success": False, "message": str(e)}, status_code=400)
    updates = {"TRULYINBOX_API_KEY": key}
    if not workspace:
        updates["TRULYINBOX_WORKSPACE_ID"] = client.workspace_id
    async with _env_lock:
        try:
            _write_env_file(updates)
        except (OSError, ValueError, TypeError) as e:
            logger.warning("Failed to write .env: %s", e)
            return {"success": False, "message": "Could not write .env file."}
    state = _state()
    await state.init_db()
    await ti.set_choice(state, "connected")
    return {"success": True, "message": d.check_warmup_service(health, warmup).detail}


@app.get("/api/rename-notice")
async def get_rename_notice():
    """Whether to say "Harvey is now Sellbird": once, after an upgrade moved files."""
    from sellbird import legacy
    return {"show": legacy.welcome_pending(legacy.PROJECT_ROOT)}


@app.post("/api/rename-notice/dismiss")
async def dismiss_rename_notice():
    from sellbird import legacy
    legacy.dismiss_welcome(legacy.PROJECT_ROOT)
    return {"success": True}


@app.post("/api/trulyinbox/other")
async def trulyinbox_other():
    """The user warms their mailbox with another service: stop recommending one."""
    from sellbird.integrations import trulyinbox as ti
    state = _state()
    await state.init_db()
    await ti.set_choice(state, "other")
    return {"success": True}


# ── Your offer: what every first email ends by offering (sellbird.offer) ──

def _offer_config_file() -> Path:
    """Where the offer is saved. The tracked sellbird.yaml template stays
    untrained: your offer goes in the gitignored sellbird.local.yaml, which
    then holds your whole config (as `sellbird train` does)."""
    target = _resolve_config_file()
    if target.name == "sellbird.yaml":
        local = target.with_name("sellbird.local.yaml")
        if not local.exists():
            shutil.copyfile(target, local)
        target = local
    return target


async def _offer_brain():
    from sellbird.ai_cost_control import CostControlManager
    from sellbird.brain import Brain
    from sellbird.config import load_config
    config = load_config()
    state = _state()
    await state.init_db()
    budget_manager = CostControlManager(state)
    brain = Brain(state, config.brain)
    brain.budget_manager = budget_manager
    return brain, state, config


@app.get("/api/offer")
async def get_offer():
    from sellbird.config import load_config
    from sellbird.offer import offer_view
    try:
        return offer_view(load_config())
    except (ValueError, TypeError, OSError) as e:
        return JSONResponse({"error": f"Couldn't read your config: {e}"}, status_code=500)


@app.post("/api/offer/suggest")
async def suggest_offer():
    """A few offers that fit your product. One model call; nothing is saved."""
    from sellbird.offer import suggest_offers
    try:
        brain, _, config = await _offer_brain()
        ideas = await suggest_offers(brain, config)
    except (ValueError, TypeError, OSError) as e:
        logger.warning(f"Offer suggestions failed: {e}")
        return JSONResponse({"error": "Sellbird couldn't come up with offers just now. Try again."},
                            status_code=502)
    if not ideas:
        return JSONResponse({"error": "Sellbird couldn't come up with offers just now. Try again."},
                            status_code=502)
    return {"ideas": ideas}


@app.post("/api/offer/preview")
async def preview_offer(request: Request):
    """One real first email written with this offer. Nothing is saved or sent."""
    from sellbird.offer import MAX_OFFER_CHARS, preview_email
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    entry = " ".join(str((body or {}).get("entry") or "").split())[:MAX_OFFER_CHARS]
    if not entry:
        return JSONResponse({"ok": False, "message": "Write an offer first."}, status_code=400)
    try:
        brain, state, config = await _offer_brain()
        return await preview_email(brain, state, config, entry)
    except (ValueError, TypeError, OSError) as e:
        logger.warning(f"Offer preview failed: {e}")
        return JSONResponse({"ok": False, "message": "The preview failed. Try again."}, status_code=502)


@app.post("/api/offer")
async def save_offer_route(request: Request):
    """Save the offer to product.offer.entry. The Writer reads it on its next run."""
    from sellbird.offer import MAX_OFFER_CHARS, save_offer
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    entry = " ".join(str((body or {}).get("entry") or "").split())[:MAX_OFFER_CHARS]
    ideas = (body or {}).get("ideas")
    ideas = [str(i) for i in ideas] if isinstance(ideas, list) else None
    target = _offer_config_file()
    try:
        save_offer(target, entry, ideas)
        from sellbird.offer import PROPOSED_KEY
        state = _state()
        await state.init_db()
        await state.delete_setting(PROPOSED_KEY)
    except (sqlite3.Error, OSError) as e:
        return JSONResponse({"success": False, "message": f"Couldn't save to {target.name}: {e}"},
                            status_code=500)
    return {"success": True, "entry": entry,
            "message": "Saved. Every new first email ends with this offer." if entry
                       else "Saved. With no offer, first emails end with a question."}


@app.get("/api/company")
async def get_company():
    """Your company: everything Sellbird writes from, and any offer your agent proposed."""
    from sellbird.config import load_config
    from sellbird.offer import PROPOSED_KEY, company_view
    try:
        state = _state()
        await state.init_db()
        raw = await state.get_setting(PROPOSED_KEY)
        proposed = json.loads(raw) if raw else None
        return company_view(load_config(), PROJECT_ROOT, proposed)
    except (ValueError, TypeError, OSError) as e:
        return JSONResponse({"error": f"Couldn't read your config: {e}"}, status_code=500)


@app.post("/api/company")
async def save_company_route(request: Request):
    """Save one edited section of Your company to the config file."""
    from sellbird.offer import save_company
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    section = str((body or {}).get("section") or "")
    fields = (body or {}).get("fields")
    if not isinstance(fields, dict) or not fields:
        return JSONResponse({"success": False, "message": "Nothing to save."}, status_code=400)
    try:
        save_company(_offer_config_file(), section, fields)
    except ValueError as e:
        return JSONResponse({"success": False, "message": f"Not saved: {e}."}, status_code=400)
    except (TypeError, OSError) as e:
        return JSONResponse({"success": False, "message": f"Couldn't save: {e}"}, status_code=500)
    return {"success": True, "message": "Saved. New emails use it from the next draft."}


@app.post("/api/offer/propose")
async def propose_offer(request: Request):
    """Your agent's proposed offer, waiting for you to use or dismiss it on
    Your company. Proposing changes nothing that's sent."""
    from sellbird.offer import MAX_OFFER_CHARS, PROPOSED_KEY
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    entry = " ".join(str((body or {}).get("entry") or "").split())[:MAX_OFFER_CHARS]
    why = " ".join(str((body or {}).get("why") or "").split())[:500]
    if not entry:
        return JSONResponse({"ok": False, "message": "An offer is required."}, status_code=400)
    state = _state()
    await state.init_db()
    await state.set_setting(PROPOSED_KEY, json.dumps({"entry": entry, "why": why,
                                                      "at": datetime.now(UTC).isoformat()}))
    return {"ok": True, "message": "Proposed. The user confirms it on the Your company tab "
                                    "(dashboard → Your company → Your offer → Use this offer)."}


@app.delete("/api/offer/propose")
async def dismiss_proposed_offer():
    from sellbird.offer import PROPOSED_KEY
    state = _state()
    await state.init_db()
    await state.delete_setting(PROPOSED_KEY)
    return {"success": True}


@app.post("/api/settings/test-instantly")
async def test_instantly(request: Request):
    """Test an Instantly API key."""
    try:
        data = await request.json()
    except ValueError:
        data = {}
    api_key = str(data.get("api_key", "") or "")
    if not api_key:
        return {"success": False, "message": "No API key provided."}
    try:
        import httpx
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                "https://api.instantly.ai/api/v2/accounts",
                headers={"Authorization": f"Bearer {api_key}"},
            )
            if resp.status_code == 200:
                return {"success": True, "message": "Connected to Instantly."}
            else:
                return {"success": False, "message": f"API returned {resp.status_code}. Check your key."}
    except (ValueError, TypeError, OSError) as e:
        return {"success": False, "message": f"Connection failed: {e!s}"}


# ── Companies ──


# The Companies tab shows the best-fit companies, up to this many; the CSV has all.
COMPANIES_TAB_LIMIT = 2000


@app.get("/api/companies")
async def get_companies():
    """Companies with contact counts, fit score and register status, best fit first."""
    rows = await query_db("""
        SELECT c.*,
            (SELECT COUNT(*) FROM prospects p WHERE p.company_id = c.id) as contact_count
        FROM companies c ORDER BY c.created_at DESC
    """)
    fit_snapshots = []
    try:
        from sellbird.config import load_config
        from sellbird.register import build_register
        register = {r["id"]: r for r in await build_register(query_db, load_config())}
        for c in rows:
            r = register.get(c["id"])
            if r:
                c["fit"], c["fit_reasons"] = r["fit"], r["fit_reasons"]
                c["register_status"], c["register_why"] = r["status"], r["why_not_contacted"]
                c["fit_explanation"] = r["fit_explanation"]
                fit_snapshots.append((c["id"], r["fit_explanation"]))
        rows.sort(key=lambda c: c.get("fit", 0), reverse=True)
    except (ValueError, TypeError, OSError) as e:
        # A config that won't load must not take the Companies tab down with it.
        logger.warning(f"Company fit unavailable: {e}")
    if fit_snapshots:
        state = _state()
        await state.init_db()
        await state.record_company_fit_scores(fit_snapshots)
    return rows[:COMPANIES_TAB_LIMIT]


@app.get("/api/export/companies.csv")
async def export_companies():
    """The company register: every company, why it fits, why it wasn't contacted."""
    from sellbird.config import load_config
    from sellbird.register import build_register, to_csv
    try:
        text = to_csv(await build_register(query_db, load_config()))
    except (ValueError, TypeError, OSError) as e:
        logger.warning("Company register export failed: %s", e)
        return PlainTextResponse(f"Company register export failed: {e}", status_code=500)
    return PlainTextResponse(
        "﻿" + text,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="company-register.csv"'},
    )


@app.get("/api/companies/{company_id}/profile")
async def get_company_profile(company_id: str):
    """One company's facts for its detail card: the register row plus what
    Sellbird observed on its site (latest value per signal, with the page)."""
    rows = await query_db("SELECT * FROM companies WHERE id = ?", (company_id,))
    if not rows:
        return JSONResponse({"error": "not found"}, status_code=404)
    observations = await query_db(
        "SELECT o.signal_code, o.value_text, o.value_num, o.evidence_url, o.observed_at, "
        "COALESCE(s.label, o.signal_code) AS label FROM observations o "
        "LEFT JOIN signal_codes s ON s.code = o.signal_code "
        "WHERE o.company_id = ? AND o.prospect_id = '' ORDER BY o.observed_at DESC LIMIT 200",
        (company_id,),
    )
    register = {}
    try:
        from sellbird.config import load_config
        from sellbird.register import build_register
        register = next(iter(await build_register(query_db, load_config(), company_id)), {})
    except (ValueError, TypeError, OSError) as e:
        logger.warning(f"Company profile register unavailable: {e}")
    attempts = await _state().get_profile_attempts(company_id=company_id, limit=5)
    return {"company": rows[0], "register": register, "observations": observations,
            "profile_attempts": attempts}


@app.get("/api/companies/{company_id}/contacts")
async def get_company_contacts(company_id: str):
    """Get all contacts for a specific company."""
    rows = await query_db(
        "SELECT * FROM prospects WHERE company_id = ? ORDER BY score DESC",
        (company_id,),
    )
    return rows


# ── Feedback ──


@app.post("/api/feedback")
async def add_feedback(request: Request):
    """Add a comment/feedback on any entity."""
    try:
        data = await request.json()
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    entity_type = str(data.get("entity_type", "") or "")[:50]
    entity_id = str(data.get("entity_id", "") or "")[:100]
    comment = str(data.get("comment", "") or "").strip()[:4000]
    if not comment:
        return {"success": False, "message": "Comment is required."}
    feedback_id = uuid.uuid4().hex[:12]
    try:
        state = _state()
        await state.init_db()
        async with state._connect() as db:
            await db.execute(
                "INSERT INTO feedback (id, entity_type, entity_id, comment) VALUES (?, ?, ?, ?)",
                (feedback_id, entity_type, entity_id, comment),
            )
            await db.commit()
    except (ValueError, TypeError, OSError) as e:
        logger.warning("Failed to save feedback: %s", e)
        return {"success": False, "message": "Could not save feedback."}
    return {"success": True, "id": feedback_id}


@app.get("/api/feedback/{entity_type}/{entity_id}")
async def get_feedback(entity_type: str, entity_id: str):
    """Get feedback for an entity."""
    rows = await query_db(
        "SELECT * FROM feedback WHERE entity_type = ? AND entity_id = ? ORDER BY created_at DESC",
        (entity_type, entity_id),
    )
    return rows


# ── R Flow runtime status ──


@app.get("/api/system/status")
async def get_system_status():
    """Read-only status for resident services and on-demand operations."""
    status = {
        "backend": {"state": "active", "detail": "R Flow API is responding."},
        "dashboard": {"state": "active", "detail": "Local dashboard is responding."},
        "database": {"state": "not_configured", "detail": "The existing SQLite database is not present."},
        "inbox_sync": {"state": "not_configured", "detail": "No inbox sync history is available."},
        "claude": {
            "state": "inactive",
            "detail": "Claude runs only when an operator requests analysis or a draft.",
        },
        "reply_autonomy": {"state": "not_configured", "mode": "manual_review"},
        "pause_all": {"state": "not_configured", "paused": None},
        "sending": {"state": "not_configured", "paused": None, "reason": ""},
        "outbox": {
            "state": "not_configured",
            "pending_review": 0,
            "approved": 0,
            "sending": 0,
        },
        "recent_events": [],
    }
    locator = _database_locator()
    if not storage.exists(locator):
        return status

    try:
        if storage.manages_schema(locator):
            await _state().init_db()
        outbox = {
            row["status"]: row["count"]
            for row in await query_db(
                "SELECT status, COUNT(*) AS count FROM outbox GROUP BY status"
            )
        }
        sync_rows = await query_db(
            "SELECT status, completed_at FROM inbox_sync_runs "
            "ORDER BY started_at DESC LIMIT 1"
        )
        sync = sync_rows[0] if sync_rows else None
        settings = {
            row["key"]: row["value"]
            for row in await query_db(
                "SELECT key, value FROM settings WHERE key IN "
                "('operator_center.reply_mode', 'operator_center.pause_all', 'sending_paused')"
            )
        }
        events = [
            {"action": row["action_type"], "source": row["agent"], "at": row["created_at"]}
            for row in await query_db(
                "SELECT action_type, agent, created_at FROM actions "
                "ORDER BY rowid DESC LIMIT 8"
            )
        ]
    except (sqlite3.Error, OSError) as exc:
        logger.error("Could not read R Flow system status (%s)", type(exc).__name__)
        status["database"] = {
            "state": "error",
            "detail": "The configured database could not be read or is not ready.",
        }
        status["inbox_sync"] = {"state": "error", "detail": "Inbox status is unavailable."}
        status["reply_autonomy"] = {"state": "error", "mode": "unknown"}
        status["pause_all"] = {"state": "error", "paused": None}
        status["sending"] = {"state": "error", "paused": None, "reason": ""}
        status["outbox"]["state"] = "error"
        return status

    database_status = {
        "state": "active",
        "detail": "The configured PostgreSQL database is readable."
        if storage.manages_schema(locator)
        else "The existing SQLite database is readable.",
    }
    if not storage.manages_schema(locator):
        database_status["size_bytes"] = DB_PATH.stat().st_size
    status["database"] = database_status
    if sync is None:
        status["inbox_sync"] = {
            "state": "inactive",
            "detail": "No sync has been recorded; inbox sync is started explicitly from Inbox.",
        }
    if sync is not None:
        status["inbox_sync"] = {
            "state": "error" if sync["status"] == "failed" else "inactive",
            "detail": "Inbox sync is on-demand; no background sync process is running.",
            "last_result": sync["status"],
            "last_completed_at": sync["completed_at"],
        }
    mode = settings.get("operator_center.reply_mode") or "manual_review"
    if mode in ("manual_review", "first_five", "guarded_automation"):
        status["reply_autonomy"] = {"state": "active", "mode": mode}
    else:
        status["reply_autonomy"] = {"state": "error", "mode": "unknown"}
    paused = settings.get("operator_center.pause_all")
    if paused in (None, "", "1"):
        status["pause_all"] = {"state": "active" if paused == "1" else "inactive",
                               "paused": paused == "1"}
    else:
        status["pause_all"] = {"state": "error", "paused": None}
    sending_reason = settings.get("sending_paused") or ""
    status["sending"] = {
        "state": "active" if sending_reason else "inactive",
        "paused": bool(sending_reason),
        "reason": sending_reason,
    }
    status["outbox"] = {
        "state": "active" if outbox.get("sending", 0) else "inactive",
        "pending_review": outbox.get("pending_review", 0),
        "approved": outbox.get("approved", 0),
        "sending": outbox.get("sending", 0),
    }
    status["recent_events"] = events
    return status


async def _acquisition_plan() -> dict:
    """Return the authoritative next acquisition stage and eligible records.

    The dashboard's Next panel and the Go action both consume this single plan;
    neither infers the next stage from counters independently.
    """
    from sellbird.acquisition_engine import AcquisitionEngine
    from sellbird.config import load_config, load_env

    try:
        state = _state()
        await state.init_db()
        config = load_config(str(_resolve_config_file()))
        engine = AcquisitionEngine(state, config, load_env())
        return await engine.plan()
    except (ValueError, TypeError, OSError) as exc:
        logger.warning("acquisition plan unavailable: %s", type(exc).__name__)
        return {"error": f"Could not read acquisition plan: {type(exc).__name__}"}


@app.get("/api/acquisition/status")
async def get_acquisition_status():
    """Return on-demand acquisition status without starting any work."""
    from sellbird.config import load_config

    try:
        state = _state()
        await state.init_db()
        config = load_config(str(_resolve_config_file()))
        from sellbird.acquisition_engine import AcquisitionEngine

        engine = AcquisitionEngine(state, config, None)
        return {
            "settings": {
                "mode": config.daily_workflow.mode,
                "profile_limit": config.daily_workflow.profile_limit,
                "draft_target": config.daily_workflow.draft_target,
                "max_spend": config.daily_workflow.max_spend,
                "legacy_schedule_configured": config.daily_workflow.enabled,
                "max_daily_sends": config.channels.email.max_daily_sends,
                "max_hourly_sends": config.channels.email.max_hourly_sends,
                "min_send_interval_minutes": config.channels.email.min_send_interval_minutes,
                "email_enabled": config.channels.email.enabled,
                "email_provider": config.channels.email.provider,
            },
            "database": {
                "available": storage.exists(_database_locator()),
                "type": "postgresql" if storage.manages_schema(_database_locator()) else "sqlite",
                "size_bytes": DB_PATH.stat().st_size if DB_PATH.is_file() else 0,
            },
            "job": await engine.status(),
        }
    except Exception as exc:
        logger.exception("Could not read acquisition status")
        return JSONResponse({"error": f"Could not read acquisition status: {type(exc).__name__}"},
                            status_code=500)


@app.get("/api/acquisition/plan")
async def get_acquisition_plan():
    """Return the authoritative next acquisition stage and eligible records.

    The dashboard and the Go action both consume this single plan, so what the
    operator sees is exactly what clicking Go executes.
    """
    return await _acquisition_plan()

@app.post("/api/acquisition/settings")
async def save_acquisition_settings(request: Request):
    """Save bounded schedule settings and audit the changed field names."""
    from sellbird.acquisition_control import update_acquisition_config

    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise TypeError("Settings must be an object")
        if body.get("enabled") is True:
            raise ValueError(
                "Scheduled acquisition has been retired. R Flow starts research and "
                "draft generation only when an operator requests it."
            )
        saved = update_acquisition_config(_resolve_config_file(), body)
        state = _state()
        await state.init_db()
        await state.log_action(
            action_type="acquisition_settings",
            agent="dashboard",
            details={"fields": sorted(body), "backup": saved["backup"]},
        )
        return {"success": True, "settings": saved}
    except ValueError as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=400)
    except Exception as exc:
        logger.exception("Could not save acquisition settings")
        return JSONResponse(
            {"success": False, "message": f"Could not save settings: {type(exc).__name__}"},
            status_code=500,
        )


@app.post("/api/acquisition/start/{action}")
async def start_acquisition(request: Request, action: str):
    """Run exactly the next available acquisition stage after operator action."""
    global _acquisition_task
    endpoint = f"/api/acquisition/start/{action}"
    if action != "next":
        return await _acquisition_failure(
            "start acquisition", endpoint, 400, message="Unknown acquisition action.")
    from sellbird.acquisition_engine import AcquisitionControlError, AcquisitionEngine
    from sellbird.config import load_config, load_env

    job_id = ""
    plan = {}
    try:
        body = await request.json()
        if not isinstance(body, dict):
            body = {}
        planned = body.get("planned")
        if not isinstance(planned, dict):
            planned = None
    except ValueError:
        planned = None
    try:
        state = _state()
        await state.init_db()
        engine = AcquisitionEngine(
            state, load_config(str(_resolve_config_file())), load_env())
        # The operator is acting on a plan that was displayed earlier: refuse to
        # silently execute a different stage or a different record set.
        if planned is not None:
            current = await engine.plan()
            sent_stage = planned.get("next_stage")
            sent_ids = set(planned.get("eligible_ids") or [])
            if (sent_stage != current["next_stage"]
                    or sent_ids != set(current["eligible_ids"])):
                return await _acquisition_failure(
                    "start acquisition", endpoint, 409, None, job_id=job_id,
                    message=("The acquisition plan changed since it was displayed: "
                             f"{current['next_stage_label']} for "
                             f"{current['eligible_count']} business(es) now. "
                             "Refresh the page and start again."),
                    plan=current)
        job = await engine.start_next()
        job_id = job["job_id"]
        plan = job.get("plan") or {}
        _acquisition_task = asyncio.create_task(engine.run(job_id))
        return {"success": True, "message": "Acquisition stage started",
                "job_id": job_id, "stage": job["stage"], "planned": job["planned"],
                "plan": plan}
    except AcquisitionControlError as exc:
        return await _acquisition_failure(
            "start acquisition", endpoint, exc.status_code, exc, job_id=job_id,
            message=str(exc), plan=exc.plan)
    except (ValueError, TypeError, OSError) as exc:
        return await _acquisition_failure(
            "start acquisition", endpoint, 500, exc, job_id=job_id)


@app.post("/api/acquisition/{action}")
async def control_acquisition(action: str):
    """Control the persistent acquisition job without changing email sending."""
    global _acquisition_task
    endpoint = f"/api/acquisition/{action}"
    if action not in ("pause", "resume", "stop"):
        return await _acquisition_failure(
            "control acquisition", endpoint, 400, message="Unknown acquisition action.")
    from sellbird.acquisition_engine import AcquisitionControlError, AcquisitionEngine
    from sellbird.config import load_config, load_env

    operation = f"{action} acquisition"
    job_id = ""
    try:
        state = _state()
        await state.init_db()
        engine = AcquisitionEngine(
            state, load_config(str(_resolve_config_file())), load_env())
        job_id = (await engine.latest_job()).get("id", "")
        if action == "resume":
            job = await engine.resume()
            _acquisition_task = asyncio.create_task(engine.run(job["job_id"]))
            return {"success": True, "message": "Acquisition resumed",
                    "job_id": job["job_id"], "stage": job["stage"]}
        result = await engine.control(action)
        return {"success": True, "message": f"Acquisition {action} requested", **result}
    except AcquisitionControlError as exc:
        return await _acquisition_failure(
            operation, endpoint, exc.status_code, exc, job_id=job_id, message=str(exc))
    except (ValueError, TypeError, OSError) as exc:
        return await _acquisition_failure(operation, endpoint, 500, exc, job_id=job_id)


async def _acquisition_failure(operation: str, endpoint: str, status_code: int,
                               exc: BaseException | None = None, *, job_id: str = "",
                               message: str = "", plan: dict | None = None) -> JSONResponse:
    """Log why an acquisition request failed and tell the operator, safely.

    Refusals the engine explains (Pause All, a disabled permission, a job
    already active) are returned as written. Unexpected errors carry the
    exception class and a sanitized detail; nothing from the environment,
    credentials or message bodies is included. A changed-plan refusal carries
    the updated plan so the operator can refresh and act on it."""
    from sellbird.logsafety import sanitize_error

    error_class = type(exc).__name__ if exc is not None else ""
    detail = sanitize_error(str(exc)) if exc is not None else ""
    at = datetime.now(UTC).isoformat(timespec="seconds")
    diagnostic = {
        "operation": operation, "endpoint": endpoint, "http_status": status_code,
        "job_id": job_id, "exception": error_class, "detail": detail, "at": at,
    }
    if status_code >= 500:
        logger.error("Acquisition request failed: %s", json.dumps(diagnostic),
                     exc_info=(type(exc), exc, exc.__traceback__) if exc else None)
        text = f"Could not {operation}: {error_class}"
        if detail:
            text += f" ({detail})"
        text += ". Details were written to the R Flow log."
    else:
        logger.warning("Acquisition request refused: %s", json.dumps(diagnostic))
        text = message or detail or f"Could not {operation}."
    try:
        state = _state()
        await state.log_action(
            action_type="acquisition_request_failed", agent="dashboard",
            details={key: value for key, value in diagnostic.items() if value != ""},
        )
    except (ValueError, TypeError, OSError) as log_exc:
        logger.warning("Could not record acquisition failure: %s", type(log_exc).__name__)
    body = {
        "success": False, "message": text, "operation": operation, "endpoint": endpoint,
        "http_status": status_code, "job_id": job_id, "error_type": error_class, "at": at,
    }
    if plan:
        body["plan"] = plan
    return JSONResponse(body, status_code=status_code)


# ── Pipeline Data (existing endpoints) ──


def _pipeline_bucket(status: str | None, stage: str | None, intent: str | None,
                     email_status: str | None = None) -> str:
    """One funnel stage per contact, from its status and latest conversation."""
    status = status or "new"
    if status in ("new", "queued"):
        return "to_write"
    if status == "contacted":
        # A bounce leaves the status alone and marks the address invalid.
        return "closed_out" if email_status == "invalid" else "contacted"
    if status == "meeting":
        return "ready_to_meet"
    if status == "replied" and stage != "closed_lost":
        if stage == "closing":
            return "ready_to_meet"
        if intent == "interested" or stage in ("presenting", "negotiating"):
            return "interested"
        return "replied"
    return "closed_out"   # lost, opted out, bounced, unwritable


@app.get("/api/stats")
async def get_stats():
    """Pipeline overview stats."""
    try:
        prospects = await query_db(
            "SELECT status, COUNT(*) as count FROM prospects GROUP BY status"
        )
        prospect_total = sum(r["count"] for r in prospects)
        prospect_map = {r["status"]: r["count"] for r in prospects}

        campaigns = await query_db(
            "SELECT status, COUNT(*) as count FROM campaigns GROUP BY status"
        )
        campaign_map = {r["status"]: r["count"] for r in campaigns}

        conversations = await query_db(
            "SELECT status, COUNT(*) as count FROM conversations GROUP BY status"
        )
        convo_map = {r["status"]: r["count"] for r in conversations}

        # Where each contact stands. Prospect status alone stops at
        # "replied"; how a reply went lives on its latest conversation.
        rows = await query_db("""
            SELECT p.status, p.email_status, l.stage, l.intent, COUNT(*) AS count FROM prospects p
            LEFT JOIN (SELECT prospect_id, stage, intent, ROW_NUMBER() OVER (
                         PARTITION BY prospect_id ORDER BY updated_at DESC, created_at DESC) AS rn
                       FROM conversations) l ON l.prospect_id = p.id AND l.rn = 1
            GROUP BY p.status, p.email_status, l.stage, l.intent
        """)
        pipeline = dict.fromkeys(
            ("to_write", "contacted", "replied", "interested", "ready_to_meet", "closed_out"), 0)
        for r in rows:
            pipeline[_pipeline_bucket(r["status"], r["stage"], r["intent"],
                                      r["email_status"])] += r["count"]

        actions = await query_db("SELECT COUNT(*) as count FROM actions")
        action_count = actions[0]["count"] if actions else 0

        # usage_log rows are keyed by the LOCAL date (increment_usage /
        # get_usage_today use date.today()); SQLite's date('now') is UTC and
        # can select a different day's counts on either side of UTC midnight.
        usage = await query_db(
            "SELECT claude_calls, codex_calls FROM usage_log WHERE date = ?",
            (date.today().isoformat(),),
        )
        usage_today = (usage[0]["claude_calls"] or 0) if usage else 0
        codex_today = (usage[0]["codex_calls"] or 0) if usage else 0

        return {
            "prospects": {"total": prospect_total, "by_status": prospect_map},
            "campaigns": {"total": sum(campaign_map.values()), "by_status": campaign_map},
            "conversations": {"total": sum(convo_map.values()), "by_status": convo_map},
            "pipeline": pipeline,
            "actions_total": action_count,
            "claude_calls_today": usage_today,
            "codex_calls_today": codex_today,
            "brain_provider": _active_provider(),
            "brain_status": await _brain_status(),
        }
    except (ValueError, TypeError, OSError) as e:
        return {"error": str(e)}


_USAGE_SUM = (
    "COUNT(DISTINCT CASE WHEN session_id != '' THEN session_id ELSE id END) AS calls, "
    "COALESCE(SUM(input_tokens), 0) AS input_tokens, "
    "COALESCE(SUM(output_tokens), 0) AS output_tokens, "
    "COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens, "
    "COALESCE(SUM(cache_creation_tokens), 0) AS cache_creation_tokens, "
    "ROUND(COALESCE(SUM(cost_usd), 0), 4) AS cost_usd"
)

_quota_clients: dict = {}


def _active_brain():
    """The brain config sellbird.yaml selects (None if unreadable)."""
    try:
        from sellbird.config import load_brain_config
        return load_brain_config()
    except (ValueError, TypeError, OSError):
        return None


async def _brain_status() -> dict:
    """Last recorded brain health transition ({} if none): lets the
    dashboard say "Codex paused: <why>" instead of looking healthy."""
    from sellbird.brain import BRAIN_STATUS_KEY, active_brain_status
    rows = await query_db("SELECT value FROM settings WHERE key = ?", (BRAIN_STATUS_KEY,))
    # Only the configured provider's health (a stale Codex pause isn't
    # Claude's).
    return active_brain_status(rows[0]["value"], _active_provider()) if rows else {}


def _active_provider() -> str:
    brain = _active_brain()
    return brain.provider if brain else ""


def _quota_client_for(provider: str, model: str = ""):
    """One cached quota reader per provider (and Codex model). Each reads
    only its own subscription, so a Claude gauge is never shown as Codex or
    vice versa, and Codex shows the bucket metering the configured model."""
    key = (provider, model if provider == "codex" else "")
    if key not in _quota_clients:
        if provider == "codex":
            from sellbird.codex import CodexClient, CodexQuotaClient
            _quota_clients[key] = CodexQuotaClient(CodexClient(model=model))
        elif provider == "claude":
            from sellbird.integrations.quota import QuotaClient
            _quota_clients[key] = QuotaClient()
        else:
            return None
    return _quota_clients[key]


@app.get("/api/usage")
async def get_usage():
    """Token/cost accounting + live subscription quota for the Usage tab."""

    totals = {}
    for label, where in (
        ("today", "date(created_at) = date('now')"),
        ("week", "created_at >= datetime('now', '-7 days')"),
        ("month", "created_at >= datetime('now', '-30 days')"),
    ):
        rows = await query_db(f"SELECT {_USAGE_SUM} FROM usage_events WHERE {where}")
        totals[label] = rows[0] if rows else {}

    def grouped(expr, alias):
        return (
            f"SELECT {expr} AS {alias}, {_USAGE_SUM} FROM usage_events "
            f"WHERE created_at >= datetime('now', '-30 days') "
            f"GROUP BY {alias} ORDER BY output_tokens DESC LIMIT 25"
        )

    by_agent = await query_db(grouped("CASE WHEN agent = '' THEN 'other' ELSE agent END", "agent"))
    by_task = await query_db(grouped("CASE WHEN task = '' THEN 'other' ELSE task END", "task"))
    by_model = await query_db(grouped("CASE WHEN model = '' THEN 'unknown' ELSE model END", "model"))
    by_provider = await query_db(grouped("provider", "provider"))
    by_day = await query_db(
        f"SELECT date(created_at) AS day, {_USAGE_SUM} FROM usage_events "
        f"WHERE created_at >= datetime('now', '-30 days') "
        f"GROUP BY day ORDER BY day ASC"
    )

    brain = _active_brain()
    provider = brain.provider if brain else ""
    quota = None
    try:
        client = _quota_client_for(provider, brain.model if brain else "")
        if client is not None:
            quota = await client.get_utilization()
    except (ValueError, TypeError, OSError) as e:
        logger.debug("Quota lookup failed: %s", e)

    operations = None
    if storage.exists(_database_locator()):
        state = _state()
        await state.init_db()
        operations = await state.operational_usage(window_days=30)
    return {
        "provider": provider,
        "quota": quota,
        # Whose quota this is, even when it couldn't be read, so the UI shows
        # "unavailable" for the active provider instead of hiding the gauge.
        "quota_provider": provider,
        "quota_status": ("available" if quota else "unavailable") if provider else "",
        "by_provider": by_provider,
        "totals": totals,
        "by_day": by_day,
        "by_agent": by_agent,
        "by_task": by_task,
        "by_model": by_model,
        "operations": operations,
    }


# ── AI Cost Control API ──────────────────────────────────────────────────

@app.get("/api/ai/cost/overview")
async def ai_cost_overview():
    """Global AI cost overview: actual/estimated/unknown cost, remaining
    budget, call counts by provider/model/agent/task."""
    from sellbird.ai_cost_control import (
        STATE_DISABLED,
        CostControlManager,
    )
    state = _state()
    await state.init_db()
    cm = CostControlManager(state)
    config = await cm.get_budget_config()
    remaining = await cm.get_remaining()

    async with state._connect() as db:
        rows = await db.execute(
            """SELECT
                 CASE WHEN cost_usd IS NULL THEN 'unknown'
                      WHEN reconciled_at IS NOT NULL THEN 'actual'
                      ELSE 'estimated' END AS certainty,
                 COUNT(*) AS calls,
                 COALESCE(SUM(cost_usd), 0) AS cost_usd,
                 COALESCE(SUM(input_tokens), 0) AS input_tokens,
                 COALESCE(SUM(output_tokens), 0) AS output_tokens
               FROM usage_events
               WHERE created_at >= datetime('now', '-30 days')
               GROUP BY certainty"""
        )
        by_certainty = {}
        for r in await rows.fetchall():
            by_certainty[r[0]] = {"calls": r[1], "cost_usd": r[2],
                                  "input_tokens": r[3], "output_tokens": r[4]}

        rows = await db.execute(
            """SELECT provider, model, COUNT(*) AS calls,
                      COALESCE(SUM(cost_usd), 0) AS cost_usd
                 FROM usage_events
                WHERE created_at >= datetime('now', '-30 days')
                GROUP BY provider, model
                ORDER BY calls DESC"""
        )
        by_provider_model = [{"provider": r[0], "model": r[1], "calls": r[2],
                              "cost_usd": r[3]} for r in await rows.fetchall()]

        rows = await db.execute(
            """SELECT agent, task, COUNT(*) AS calls,
                      COALESCE(SUM(cost_usd), 0) AS cost_usd
                 FROM usage_events
                WHERE created_at >= datetime('now', '-30 days')
                GROUP BY agent, task
                ORDER BY calls DESC"""
        )
        by_agent_task = [{"agent": r[0] or "other", "task": r[1] or "other",
                          "calls": r[2], "cost_usd": r[3]}
                         for r in await rows.fetchall()]

        rows = await db.execute(
            """SELECT date(created_at) AS day, COUNT(*) AS calls,
                      COALESCE(SUM(cost_usd), 0) AS cost_usd
                 FROM usage_events
                WHERE created_at >= datetime('now', '-30 days')
                GROUP BY day
                ORDER BY day ASC"""
        )
        by_day = [{"day": r[0], "calls": r[1], "cost_usd": r[2]}
                  for r in await rows.fetchall()]

    return {
        "activation": remaining.get("activation_state", STATE_DISABLED),
        "certainty": by_certainty,
        "by_provider_model": by_provider_model,
        "by_agent_task": by_agent_task,
        "by_day": by_day,
        "budget": {
            "daily_budget_usd": config.daily_budget_usd,
            "monthly_budget_usd": config.monthly_budget_usd,
            "max_cost_per_job_usd": config.max_cost_per_job_usd,
            "max_cost_per_company_usd": config.max_cost_per_company_usd,
            "max_calls_per_job": config.max_calls_per_job,
            "max_calls_per_company": config.max_calls_per_company,
            "max_output_tokens": config.max_output_tokens,
            "strict_cost_policy": config.strict_cost_policy,
            "is_configured": config.is_configured(),
        },
        "remaining": remaining,
    }


@app.post("/api/ai/cost/activate")
async def ai_cost_activate():
    """Explicitly activate paid AI operations.

    Requires complete budget configuration, valid pricing for all providers,
    and strict cost policy. Returns the activation result.
    """
    from sellbird.ai_cost_control import (
        CostControlManager,
    )
    state = _state()
    await state.init_db()
    cm = CostControlManager(state)
    success, reason = await cm.activate_budget()
    activation = await cm.get_activation_state()
    return {
        "success": success,
        "reason": reason,
        "state": activation.state,
        "active": activation.active,
    }


@app.post("/api/ai/cost/deactivate")
async def ai_cost_deactivate():
    """Deactivate paid AI operations. Blocks all paid calls."""
    from sellbird.ai_cost_control import CostControlManager
    state = _state()
    await state.init_db()
    cm = CostControlManager(state)
    await cm.deactivate_budget()
    activation = await cm.get_activation_state()
    return {
        "success": True,
        "state": activation.state,
        "active": activation.active,
    }


@app.get("/api/ai/cost/status")
async def ai_cost_status():
    """Prominent global AI spending status for the dashboard header.

    Returns the activation state and a human-readable message suitable for
    displaying "PAID AI OPERATIONS DISABLED – CONFIGURE BUDGET" when
    spending is not configured.

    Also returns model identity visibility: configured provider, legacy
    model alias, explicit model ID, model verification status, pricing
    verification status, pricing source, and pricing effective date.
    """
    from sellbird.ai_cost_control import (
        STATE_ACTIVE,
        STATE_AWAITING,
        STATE_BLOCKED,
        STATE_DISABLED,
        STATE_EXHAUSTED,
        CostControlManager,
    )
    from sellbird.config import load_config
    state = _state()
    await state.init_db()
    cm = CostControlManager(state)
    activation = await cm.get_activation_state()
    remaining = await cm.get_remaining()

    # Model identity visibility from configuration
    config = load_config()
    brain_cfg = config.brain
    model_id_configured = bool(brain_cfg.model_id)
    pricing_verified = bool(brain_cfg.pricing_verified)

    messages = {
        STATE_DISABLED: "PAID AI OPERATIONS DISABLED – CONFIGURE BUDGET",
        STATE_AWAITING: "PAID AI OPERATIONS AWAITING CONFIGURATION",
        STATE_ACTIVE: "PAID AI OPERATIONS ACTIVE",
        STATE_EXHAUSTED: "PAID AI OPERATIONS BLOCKED – BUDGET EXHAUSTED",
        STATE_BLOCKED: "PAID AI OPERATIONS BLOCKED – CONFIGURATION ERROR",
    }

    # Build model-specific warnings
    model_warnings = []
    if not model_id_configured:
        model_warnings.append(
            "Paid AI is blocked: an explicit model ID has not been configured."
        )
    if not pricing_verified:
        model_warnings.append(
            "Pricing is not verified for the configured model."
        )

    combined_message = messages.get(activation.state, "PAID AI OPERATIONS UNKNOWN STATE")
    if model_warnings:
        combined_message += " " + " ".join(model_warnings)

    return {
        "state": activation.state,
        "active": activation.active,
        "message": combined_message,
        "reason": activation.reason,
        "daily_budget_usd": remaining.get("daily_remaining_usd"),
        "monthly_budget_usd": remaining.get("monthly_remaining_usd"),
        "daily_remaining_usd": remaining.get("daily_remaining_usd"),
        "monthly_remaining_usd": remaining.get("monthly_remaining_usd"),
        "hard_stopped": remaining.get("hard_stopped", False),
        # Model identity visibility
        "model": {
            "provider": brain_cfg.provider,
            "alias": brain_cfg.model or None,
            "model_id": brain_cfg.model_id or None,
            "model_label": brain_cfg.model_label or None,
            "model_id_configured": model_id_configured,
            "pricing_verified": pricing_verified,
            "pricing_source": brain_cfg.pricing_source or None,
            "pricing_effective": brain_cfg.pricing_effective or None,
            "config_version": brain_cfg.config_version,
        },
    }


@app.get("/api/ai/cost/budget")
async def ai_cost_budget():
    """Current budget configuration and remaining amounts."""
    from sellbird.ai_cost_control import CostControlManager
    state = _state()
    await state.init_db()
    cm = CostControlManager(state)
    config = await cm.get_budget_config()
    remaining = await cm.get_remaining()
    hard_stopped = await cm.is_hard_stopped()
    return {
        "config": {
            "daily_budget_usd": config.daily_budget_usd,
            "monthly_budget_usd": config.monthly_budget_usd,
            "max_cost_per_job_usd": config.max_cost_per_job_usd,
            "max_cost_per_company_usd": config.max_cost_per_company_usd,
            "max_calls_per_job": config.max_calls_per_job,
            "max_calls_per_company": config.max_calls_per_company,
            "max_output_tokens": config.max_output_tokens,
            "strict_cost_policy": config.strict_cost_policy,
            "is_configured": config.is_configured(),
        },
        "remaining": remaining,
        "hard_stopped": hard_stopped,
    }


@app.post("/api/ai/cost/budget")
async def ai_cost_set_budget(request: Request):
    """Set the global AI budget configuration."""
    from sellbird.ai_cost_control import BudgetConfig, CostControlManager
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
    state = _state()
    await state.init_db()
    cm = CostControlManager(state)
    config = BudgetConfig(
        daily_budget_usd=body.get("daily_budget_usd"),
        monthly_budget_usd=body.get("monthly_budget_usd"),
        max_cost_per_job_usd=body.get("max_cost_per_job_usd"),
        max_cost_per_company_usd=body.get("max_cost_per_company_usd"),
        max_calls_per_job=body.get("max_calls_per_job"),
        max_calls_per_company=body.get("max_calls_per_company"),
        max_output_tokens=body.get("max_output_tokens"),
        strict_cost_policy=bool(body.get("strict_cost_policy", False)),
    )
    await cm.set_budget_config(config)
    return {"success": True, "config": {
        "daily_budget_usd": config.daily_budget_usd,
        "monthly_budget_usd": config.monthly_budget_usd,
        "max_cost_per_job_usd": config.max_cost_per_job_usd,
        "max_cost_per_company_usd": config.max_cost_per_company_usd,
        "max_calls_per_job": config.max_calls_per_job,
        "max_calls_per_company": config.max_calls_per_company,
        "max_output_tokens": config.max_output_tokens,
        "strict_cost_policy": config.strict_cost_policy,
    }}


@app.get("/api/ai/cost/pricing")
async def ai_cost_pricing():
    """List configured model pricing."""
    state = _state()
    await state.init_db()
    async with state._connect() as db:
        rows = await db.execute(
            """SELECT provider, model, input_per_1m_usd, output_per_1m_usd,
                      cached_input_per_1m_usd, currency, source, effective_from
                 FROM ai_model_pricing
                 ORDER BY provider, model"""
        )
        pricing = [{"provider": r[0], "model": r[1],
                    "input_per_1m_usd": r[2], "output_per_1m_usd": r[3],
                    "cached_input_per_1m_usd": r[4], "currency": r[5],
                    "source": r[6], "effective_from": r[7]}
                   for r in await rows.fetchall()]
    return {"pricing": pricing}


@app.post("/api/ai/cost/pricing")
async def ai_cost_set_pricing(request: Request):
    """Set or update pricing for a provider/model."""
    from sellbird.ai_cost_control import CostControlManager
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
    provider = body.get("provider", "")
    model = body.get("model", "")
    if not provider or not model:
        return JSONResponse({"error": "provider and model are required"}, status_code=400)
    state = _state()
    await state.init_db()
    cm = CostControlManager(state)
    await cm.set_pricing(
        provider=provider,
        model=model,
        input_per_1m_usd=float(body.get("input_per_1m_usd", 0) or 0),
        output_per_1m_usd=float(body.get("output_per_1m_usd", 0) or 0),
        cached_input_per_1m_usd=float(body.get("cached_input_per_1m_usd", 0) or 0),
        currency=body.get("currency", "USD") or "USD",
        source=body.get("source", "") or "",
    )
    return {"success": True}


@app.get("/api/ai/cost/reservations")
async def ai_cost_reservations():
    """List recent budget reservations."""
    state = _state()
    await state.init_db()
    async with state._connect() as db:
        rows = await db.execute(
            """SELECT id, job_id, company_id, provider, model, reserved_usd,
                      used_usd, released_usd, created_at, reconciled_at
                 FROM ai_budget_reservations
                 ORDER BY created_at DESC
                 LIMIT 100"""
        )
        reservations = [{"id": r[0], "job_id": r[1], "company_id": r[2],
                         "provider": r[3], "model": r[4],
                         "reserved_usd": r[5], "used_usd": r[6],
                         "released_usd": r[7], "created_at": r[8],
                         "reconciled_at": r[9],
                         "remaining_usd": max(0.0, r[5] - r[6] - r[7])}
                        for r in await rows.fetchall()]
    return {"reservations": reservations}


@app.get("/api/prospects")
async def get_prospects():
    rows = await query_db("SELECT * FROM prospects ORDER BY created_at DESC LIMIT 200")
    # Someone whose opt-out was undone keeps a way to see what happened.
    undone = {r["pid"] for r in await query_db(
        "SELECT DISTINCT json_extract(details_json, '$.prospect_id') AS pid FROM actions "
        "WHERE action_type = 'opt_out_undone' AND json_valid(details_json)")}
    for r in rows:
        r["opt_out_undone"] = r.get("id") in undone
    return rows


def _state():
    from sellbird.state import StateManager
    return StateManager(db_path=_database_locator())


# What a reviewer needs next to a draft to check its claims against the facts.
OUTBOX_CONTEXT_SIGNALS = (
    "TECH_STACK", "INCUMBENT_AGENCY", "HIRING_ROLE", "RUNNING_GOOGLE_ADS", "NO_ONLINE_BOOKING",
)


def _in(ids) -> str:
    return ",".join("?" for _ in ids)


async def _with_context(items: list[dict]) -> list[dict]:
    """Attach the campaign, company, contact and signals behind each draft."""
    if not items:
        return items
    pids = sorted({i["prospect_id"] for i in items if i.get("prospect_id")})
    cids = sorted({i["campaign_id"] for i in items if i.get("campaign_id")})

    people = {r["id"]: r for r in (await query_db(
        "SELECT p.id, p.first_name, p.last_name, p.title, p.source, p.source_url, "
        "p.email, p.email_status, p.score, p.personalization_notes, p.company_id, "
        "c.name AS company_name, "
        "c.domain, c.website, c.description, c.industry AS found_by "
        "FROM prospects p LEFT JOIN companies c ON c.id = p.company_id "
        f"WHERE p.id IN ({_in(pids)})", tuple(pids)) if pids else [])}
    campaigns = {r["id"]: r["name"] for r in (await query_db(
        f"SELECT id, name FROM campaigns WHERE id IN ({_in(cids)})",
        tuple(cids)) if cids else [])}

    company_ids = sorted({p["company_id"] for p in people.values() if p.get("company_id")})
    signals: dict[str, dict[str, str]] = {}
    if company_ids:
        rows = await query_db(
            "SELECT o.company_id, o.signal_code, o.value_num, o.value_text, "
            "o.observed_at, o.run_id, "
            "COALESCE(NULLIF(sc.label, ''), o.signal_code) AS label FROM observations o "
            "LEFT JOIN signal_codes sc ON sc.code = o.signal_code "
            f"WHERE o.company_id IN ({_in(company_ids)}) "
            f"AND o.signal_code IN ({_in(OUTBOX_CONTEXT_SIGNALS)}) "
            "ORDER BY o.observed_at, o.id",
            (*company_ids, *OUTBOX_CONTEXT_SIGNALS),
        )
        # Oldest first, so the latest observation wins. A signal can be seen
        # several times at once (one HIRING_ROLE row per open role): every
        # value from the latest sighting shows, not just one of them.
        latest: dict[tuple, tuple] = {}
        for r in rows:
            if r["value_text"]:
                value = r["value_text"]
            elif r["value_num"] is None:
                value = ""
            else:
                value = "yes" if r["value_num"] else "no"
            key = (r["company_id"], r["label"])
            seen = (r["run_id"] or r["observed_at"])
            prev_seen, values = latest.get(key, (None, []))
            if seen != prev_seen:
                values = []
            if value not in values:
                values = values + [value]
            latest[key] = (seen, values)
        for (company_id, label), (_, values) in latest.items():
            signals.setdefault(company_id, {})[label] = ", ".join(v for v in values if v)

    for item in items:
        p = people.get(item.get("prospect_id")) or {}
        item["context"] = {
            "campaign": campaigns.get(item.get("campaign_id"), ""),
            "company": p.get("company_name", ""),
            "website": p.get("website") or (f"https://{p['domain']}" if p.get("domain") else ""),
            "description": p.get("description", ""),
            "found_by": p.get("found_by", ""),
            "contact": " ".join(x for x in (p.get("first_name"), p.get("last_name")) if x),
            "contact_title": p.get("title", ""),
            "contact_source": p.get("source", ""),
            "contact_source_url": p.get("source_url", ""),
            "company_id": p.get("company_id", ""),
            "email_status": p.get("email_status", ""),
            "score": p.get("score"),
            "notes": p.get("personalization_notes", ""),
            "signals": signals.get(p.get("company_id"), {}),
        }
    return items


async def _with_authorization(items: list[dict], state, config,
                              config_problem: str = "") -> list[dict]:
    """Attach recipient-specific authorization evidence to each review draft."""
    from sellbird import outreach

    for item in items:
        context = item.get("context") or {}
        if config_problem:
            context["authorization"] = {
                "status": "blocked",
                "discovery_source": context.get("contact_source_url", ""),
                "problems": [config_problem],
                "can_record": False,
                "approval_problem": config_problem,
            }
        else:
            strict_outreach = await outreach.transport_required(config, state)
            authorization = await outreach.authorization_review(
                state, config, context.get("company_id", ""), item.get("to_email", ""),
                context.get("contact_source_url", ""),
            )
            authorization["can_record"] = strict_outreach
            authorization["approval_problem"] = await outreach.outbox_approval_problem(
                state, config, item, authorization)
            context["authorization"] = authorization
    return items


@app.get("/api/outbox")
async def get_outbox_api():
    """Outbox queue + kill-switch state for the Outbox tab."""
    try:
        state = _state()
        await state.init_db()
        from pydantic import ValidationError

        from sellbird.config import ConfigError, load_config

        config_problem = ""
        try:
            config = load_config(str(_resolve_config_file()))
        except (ConfigError, ValidationError):
            config = None
            config_problem = (
                "Recipient authorization cannot be checked because the active "
                "configuration is invalid."
            )
        pending = await _with_context(
            await state.get_outbox(status="pending_review", limit=100))
        pending = await _with_authorization(pending, state, config, config_problem)
        freshness_days = getattr(
            getattr(config, "evidence", None), "freshness_days", {}
        ) if config else {}
        for item in pending:
            await state.validate_outbox_claims(
                item["id"], freshness_days=freshness_days,
                final_decision="operator_dashboard_review",
                subject=item.get("subject", ""), body=item.get("body", ""),
            )
            item["claim_validation"] = await state.get_email_claim_review(item["id"])
        # A send cut off mid-way shows up under Didn't send even when Sellbird
        # isn't running.
        await state.fail_stale_sending_outbox()
        return {
            **_compliance_view(),
            "paused": await state.get_setting("sending_paused"),
            "pending": pending,
            "authorization_review_problem": config_problem,
            # Mail going out right now leads the list.
            "approved": (await state.get_outbox(status="sending", limit=10)
                         + await state.get_outbox(status="approved", limit=50)),
            "sent": (await query_db(
                "SELECT * FROM outbox WHERE status = 'sent' "
                "ORDER BY sent_at DESC LIMIT 25")),
            "failed": (await query_db(
                "SELECT * FROM outbox WHERE status IN ('failed','rejected','cancelled') "
                "ORDER BY updated_at DESC LIMIT 25")),
        }
    except (ValueError, TypeError, OSError) as e:
        return {"error": str(e)}


@app.post("/api/outbox/{item_id}/authorization")
async def record_outbox_authorization_api(item_id: str, request: Request):
    """Record owner-entered evidence for this exact pending recipient."""
    if denied := _require_dashboard_user(request):
        return denied
    from pydantic import ValidationError

    from sellbird import outreach
    from sellbird.config import ConfigError, load_config
    from sellbird.operator_identity import (
        OperatorIdentityError,
        read_primary_operator,
    )
    from sellbird.outreach import Authorization

    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"success": False, "message": "invalid authorization form"},
                            status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"success": False, "message": "invalid authorization form"},
                            status_code=400)

    state = _state()
    await state.init_db()
    try:
        operator_name = read_primary_operator(state.db_path)
    except OperatorIdentityError:
        return JSONResponse(
            {"success": False, "message": "Primary operator configuration is invalid."},
            status_code=409)
    reviewer_name = operator_name or body.get("reviewed_by", "")
    item = await state.get_outbox_item(item_id)
    if not item or item.get("status") != "pending_review":
        return JSONResponse(
            {"success": False, "message": "Only a pending draft can receive authorization evidence."},
            status_code=409)

    try:
        config = load_config(str(_resolve_config_file()))
    except (ConfigError, ValidationError):
        return JSONResponse(
            {"success": False, "message": "Active configuration is invalid; authorization was not recorded."},
            status_code=409)
    if not await outreach.transport_required(config, state):
        return JSONResponse(
            {"success": False, "message": "Recipient authorization review is not enabled in the active policy."},
            status_code=409)

    prospect = await state.get_prospect(item.get("prospect_id") or "")
    if (not prospect or not prospect.company_id
            or str(item.get("to_email") or "").strip().lower()
            != str(prospect.email or "").strip().lower()):
        return JSONResponse(
            {"success": False, "message": "Outbox recipient does not match a complete prospect record."},
            status_code=409)
    if await state.get_company(prospect.company_id) is None:
        return JSONResponse(
            {"success": False, "message": "Company record is missing; authorization was not recorded."},
            status_code=409)

    existing_review = await outreach.authorization_review(
        state, config, prospect.company_id, prospect.email, prospect.source_url or "")
    if existing_review.get("objection") or any(
        "do-not-contact" in problem.lower() for problem in existing_review.get("problems", [])
    ):
        return JSONResponse(
            {"success": False, "message": "A suppression or do-not-contact rule blocks this recipient."},
            status_code=409)

    try:
        authorization = Authorization(
            company_id=prospect.company_id,
            email=prospect.email,
            contact_source=body.get("contact_source", ""),
            sender_legal_name=body.get("sender_legal_name", ""),
            purpose=body.get("purpose", ""),
            basis=body.get("basis", ""),
            basis_reason=body.get("basis_reason", ""),
            contact_type=body.get("contact_type", ""),
            evidence_ref=body.get("evidence_ref", ""),
            reviewed_by=reviewer_name,
            verified_at=datetime.now(UTC),
            granted_at=body.get("granted_at"),
            expires_at=body.get("expires_at"),
            prior_informed_consent=body.get("prior_informed_consent", False),
            gdpr_basis_documented=body.get("gdpr_basis_documented", False),
            transparency_documented=body.get("transparency_documented", False),
            obtained_during_sale=body.get("obtained_during_sale", False),
            own_similar_service=body.get("own_similar_service", False),
            opt_out_at_collection=body.get("opt_out_at_collection", False),
        )
    except (ValidationError, TypeError, ValueError) as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=400)

    if authorization.company_id != prospect.company_id:
        return JSONResponse(
            {"success": False, "message": "Authorization evidence does not match this company."},
            status_code=409)
    await state.store_outreach_authorization(authorization)
    await state.log_action("outreach_authorization_recorded", "dashboard", {
        "outbox_id": item_id,
        "company_id": prospect.company_id,
        "reviewed_by": reviewer_name,
        "recipient_digest": hashlib.sha256(
            authorization.email.encode("utf-8")).hexdigest()[:16],
        "basis": authorization.basis,
    })
    review = await outreach.authorization_review(
        state, config, prospect.company_id, prospect.email, prospect.source_url or "")
    approval_problem = await outreach.outbox_approval_problem(state, config, item, review)
    return {
        "success": True,
        "authorization": review,
        "approval_problem": approval_problem,
        "message": "Evidence recorded. This does not approve or send the email.",
    }


@app.get("/api/sending-mode")
async def get_sending_mode():
    """Approval (every email waits for you) or autopilot, and what that means here."""
    from sellbird.config import load_config
    from sellbird.gate import _booking_prefix, allowed_link_domains
    path = _resolve_config_file()
    try:
        config = load_config(str(path))
    except (ValueError, TypeError, OSError) as e:
        return JSONResponse({"error": f"Couldn't read {path.name}: {e}"}, status_code=500)
    state = _state()
    await state.init_db()
    return {
        "mode": config.channels.email.effective_sending_mode,
        "provider": config.channels.email.provider,
        "file": path.name,
        "your_domains": sorted(allowed_link_domains(config)),
        "booking_page": _booking_prefix(config),
        "held": await state.count_held_for_review(),
    }


@app.post("/api/sending-mode")
async def set_sending_mode(request: Request):
    """Set manual, approval queue, or automatic sending mode."""
    if denied := _require_dashboard_user(request):
        return denied
    from sellbird.config import ConfigError, set_sending_mode
    try:
        body = await request.json()
    except ValueError:
        body = None
    requested_mode = body.get("mode") if isinstance(body, dict) else None
    mode = requested_mode
    aliases = {"approval": "approval_queue", "autopilot": "automatic"}
    mode = aliases.get(mode, mode)
    if mode not in ("manual", "approval_queue", "automatic"):
        return _refuse(
            'expected mode "manual", "approval_queue" or "automatic"', 400)
    confirmations = {"automatic"}
    if requested_mode == "autopilot":
        confirmations.add("autopilot")
    if mode == "automatic" and body.get("confirm") not in confirmations:
        return _refuse(
            'Type "automatic" to confirm: R Flow will send eligible email without asking you.',
            400)
    if mode == "automatic":
        state = _state()
        from sellbird.operator_identity import (
            OperatorIdentityError,
            read_primary_operator,
        )
        try:
            if read_primary_operator(state.db_path):
                return _refuse(
                    "Single-operator mode requires manual approval for every email.",
                    409,
                )
        except OperatorIdentityError:
            return _refuse("Primary operator configuration is invalid.", 409)
    path = _resolve_config_file()
    try:
        if mode == "automatic":
            from sellbird.config import load_config
            config = load_config(str(path))
            if config.channels.email.provider == "instantly":
                return _refuse(
                    "Automatic mode requires a native Gmail, Microsoft or SMTP provider; "
                    "Instantly runs its own campaign sending outside these per-email controls.",
                    409,
                )
        set_sending_mode(mode, path)
    except ConfigError as e:
        return _refuse(str(e), 409)
    state = _state()
    await state.init_db()
    requeued = await state.requeue_autopilot_approved() if mode != "automatic" else 0
    await state.log_action("sending_mode", "dashboard", {"mode": mode, "file": path.name,
                                                         "requeued": requeued})
    out_mode = requested_mode if requested_mode in aliases else mode
    out = {"success": True, "mode": out_mode}
    if mode != "automatic":
        out["requeued"] = requeued
    return out


@app.post("/api/outbox/approve-all")
async def outbox_approve_all(request: Request):
    if denied := _require_dashboard_user(request):
        return denied
    try:
        state = _state()
        await state.init_db()
        from pydantic import ValidationError

        from sellbird import outreach
        from sellbird.config import ConfigError, load_config
        from sellbird.state import HELD_FOR_REVIEW

        try:
            config = load_config(str(_resolve_config_file()))
        except (ConfigError, ValidationError):
            return JSONResponse(
                {"success": False, "message": "Active configuration is invalid; no drafts were approved."},
                status_code=409)
        if not await outreach.transport_required(config, state):
            n = await state.approve_outbox()
            return {"success": True, "approved": n,
                    "held": await state.count_held_for_review(), "blocked_authorization": 0}
        approved = blocked = 0
        pending = await state.get_outbox(status="pending_review", limit=10000)
        for item in pending:
            if str(item.get("error") or "").startswith(HELD_FOR_REVIEW):
                continue
            problem = await outreach.outbox_approval_problem(state, config, item)
            if problem:
                blocked += 1
                continue
            approved += await state.approve_outbox(item["id"])
        return {"success": True, "approved": approved,
                "held": await state.count_held_for_review(),
                "blocked_authorization": blocked}
    except (ValueError, TypeError, OSError) as e:
        return JSONResponse({"success": False, "message": str(e)}, status_code=500)


@app.post("/api/outbox/{item_id}/approve")
async def outbox_approve(item_id: str, request: Request):
    if denied := _require_dashboard_user(request):
        return denied
    try:
        state = _state()
        await state.init_db()
        from pydantic import ValidationError

        from sellbird import outreach
        from sellbird.config import ConfigError, load_config

        item = await state.get_outbox_item(item_id)
        if not item or item.get("status") != "pending_review":
            return JSONResponse(
                {"success": False, "message": "Only pending drafts can be approved."},
                status_code=409)
        try:
            config = load_config(str(_resolve_config_file()))
        except (ConfigError, ValidationError):
            return JSONResponse(
                {"success": False, "message": "Active configuration is invalid; draft approval is blocked."},
                status_code=409)
        problem = await outreach.outbox_approval_problem(state, config, item)
        if problem:
            return JSONResponse({"success": False, "message": problem}, status_code=409)
        claim_review = await state.validate_outbox_claims(
            item_id,
            freshness_days=getattr(
                getattr(config, "evidence", None), "freshness_days", {}
            ),
            final_decision="operator_approved",
            subject=item.get("subject", ""), body=item.get("body", ""),
        )
        n = await state.approve_outbox(item_id)
        return {
            "success": bool(n),
            "claim_decision": claim_review.get("decision", "requires_review"),
            "claim_warnings": claim_review.get("warnings", []),
        }
    except (ValueError, TypeError, OSError) as e:
        return JSONResponse({"success": False, "message": str(e)}, status_code=500)


@app.post("/api/outbox/{item_id}/edit")
async def outbox_edit(item_id: str, request: Request):
    """Rewrite a draft awaiting review. Never approves it."""
    if denied := _require_dashboard_user(request):
        return denied
    try:
        body = await request.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    subject = str(body.get("subject") or "").strip()
    text = str(body.get("body") or "").strip()
    try:
        state = _state()
        await state.init_db()
        item = await state.get_outbox_item(item_id)
        if not item or item.get("status") != "pending_review":
            return JSONResponse({"success": False,
                                 "message": "Only drafts awaiting review can be edited."},
                                status_code=409)
        if item.get("kind") == "reply":
            # Gmail threads a reply by its subject: a new one would land as a
            # fresh, unthreaded email to someone who wrote in. Only the body
            # of a reply is editable; its stored subject is kept exactly.
            subject = item.get("subject") or ""
        if not subject.strip() or not text:
            return JSONResponse({"success": False,
                                 "message": "Subject and body are both required."},
                                status_code=400)
        # The sender re-checks every email before it goes out; an edit it
        # would block is refused now, while the reviewer can still fix it,
        # instead of failing quietly at send time. Content rules only: the
        # recipient isn't something an edit can change.
        from sellbird.gate import pre_send_check
        checked = text
        footer = _compliance_view()["footer"]
        if item.get("kind") == "sequence" and footer and not text.rstrip().endswith(footer):
            checked = text.rstrip() + "\n\n" + footer  # as the Sender will send it
        gate = pre_send_check("reviewer@example.com", subject, checked)
        from sellbird.email_style import style_problems
        prospect = await state.get_prospect(item.get("prospect_id") or "")
        names = [n for n in (getattr(prospect, "company", ""), getattr(prospect, "first_name", ""),
                             getattr(prospect, "last_name", "")) if n]
        style = style_problems(subject, text, shape=False, names=names,
                               kind="reply" if item.get("kind") == "reply" else "cold")
        if style:
            return JSONResponse({"success": False,
                                 "message": "The sender would hold this: the email "
                                            + "; ".join(style)},
                                status_code=400)
        if not gate:
            return JSONResponse({"success": False,
                                 "message": "The sender would have blocked this: "
                                            + "; ".join(gate.reasons)},
                                status_code=400)
        if not await state.edit_outbox_draft(item_id, subject, text):
            return JSONResponse({"success": False,
                                 "message": "Only drafts awaiting review can be edited."},
                                status_code=409)
        await state.log_action("outbox_edited", "dashboard", {
            "outbox_id": item_id,
            "old_body_sha256": hashlib.sha256(
                item.get("body", "").encode("utf-8")).hexdigest(),
            "new_body_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "old_body_chars": len(item.get("body", "")),
            "new_body_chars": len(text),
        })
        return {"success": True}
    except (ValueError, TypeError, OSError) as e:
        return JSONResponse({"success": False, "message": str(e)}, status_code=500)


# A hand send is only offered to someone Sellbird could still email: never to
# someone who replied, opted out, bounced or was already contacted.
HAND_SENDABLE_STATUSES = ("new", "queued")
HAND_SENDABLE_EMAIL = ("verified", "risky")


async def _sellbird_can_send() -> bool:
    """Can Sellbird send email itself (a connected mailbox, or Instantly)?

    Sending by hand from the dashboard is only offered when it can't: with
    two senders, any timing gap between them emails someone twice. If the
    config can't be read, the answer is yes (the safe side: no hand sends).
    """
    try:
        from sellbird.config import load_config, load_env
        from sellbird.integrations.mail_provider import (
            NATIVE_PROVIDERS,
            get_mail_provider,
        )
        config, env = load_config(), load_env()
        from sellbird.config import legacy_sending_held
        email = config.channels.email
        if not email.enabled or legacy_sending_held(config):
            return False
        if (email.provider or "").strip().lower() in NATIVE_PROVIDERS:
            provider = get_mail_provider(config, env)
            return bool(provider and provider.is_configured()) or await _extra_inboxes_connected()
        return bool(env.instantly_api_key)
    except ValueError:
        return True


async def _extra_inboxes_connected() -> bool:
    """Whether an inbox besides the main one is connected (sellbird inboxes):
    Sellbird sends from it even while the main mailbox isn't signed in."""
    return bool(await query_db("SELECT 1 FROM mailboxes WHERE state != 'retired' LIMIT 1"))


def _send_as() -> str:
    """The address Sellbird sends as, so Gmail opens the right account."""
    try:
        from sellbird.config import load_config
        return load_config().persona.email or ""
    except ValueError:
        return ""


def _compliance_view() -> dict:
    """What the Sender adds under each cold email, so a reviewer sees the
    email as it will leave, and the warning when the address is missing."""
    try:
        from sellbird.config import (
            compliance_footer_lines,
            compliance_notice,
            load_config,
        )
        config = load_config()
        return {"footer": "\n".join(compliance_footer_lines(config)),
                "compliance_notice": compliance_notice(config)}
    except ValueError:
        return {"footer": "", "compliance_notice": ""}


async def _sellbird_committed_ids() -> set[str]:
    """Everyone Sellbird has approved or sent mail for (Outbox or Instantly).

    Approved mail can be going out at this moment, so these people are past
    the point where a hand send can be recorded safely. So is anyone whose
    send was cut off mid-way: it may have reached them. A draft that only
    awaits review isn't: marking the person sent cancels it.
    """
    from sellbird.state import MAYBE_SENT_PREFIX
    ids = {r["prospect_id"] for r in await query_db(
        "SELECT DISTINCT prospect_id FROM outbox "
        "WHERE status IN ('approved', 'sending', 'sent', 'unknown_delivery') "
        "OR (status = 'failed' AND substr(error, 1, ?) = ?)",
        (len(MAYBE_SENT_PREFIX), MAYBE_SENT_PREFIX))}
    for row in await query_db(
            "SELECT prospect_ids_json FROM campaigns WHERE COALESCE(instantly_campaign_id, '') != ''"):
        try:
            found = json.loads(row.get("prospect_ids_json") or "[]")
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(found, list):
            ids.update(i for i in found if isinstance(i, str))
    return ids


async def _hand_sent_ids() -> set[str]:
    from sellbird.state import MANUAL_SEND_KEY
    rows = await query_db("SELECT key FROM settings WHERE key LIKE ?", (MANUAL_SEND_KEY + "%",))
    return {r["key"][len(MANUAL_SEND_KEY):] for r in rows}


async def _sellbird_sent_to(prospect_id: str) -> bool:
    """Did Sellbird itself email this person (native send, or an Instantly campaign)?

    A send in flight, or cut off mid-way, counts: it may have reached them.
    """
    from sellbird.state import MAYBE_SENT_PREFIX
    if await query_db(
            "SELECT 1 FROM outbox WHERE prospect_id = ? "
            "AND (status IN ('sending', 'sent', 'unknown_delivery') "
            "OR (status = 'failed' AND substr(error, 1, ?) = ?)) LIMIT 1",
            (prospect_id, len(MAYBE_SENT_PREFIX), MAYBE_SENT_PREFIX)):
        return True
    for row in await query_db(
            "SELECT prospect_ids_json FROM campaigns WHERE COALESCE(instantly_campaign_id, '') != ''"):
        try:
            if prospect_id in json.loads(row.get("prospect_ids_json") or "[]"):
                return True
        except (json.JSONDecodeError, TypeError):
            continue
    return False


def _refuse(message: str, code: int = 409):
    return JSONResponse({"success": False, "message": message}, status_code=code)


@app.post("/api/prospects/{prospect_id}/sent")
async def mark_prospect_sent(prospect_id: str, request: Request):
    """The user sent this email by hand (e.g. from Gmail): record it, or undo it."""
    if denied := _require_dashboard_user(request):
        return denied
    from sellbird.state import HAND_SENT_REASON, MANUAL_SEND_KEY
    try:
        try:
            body = await request.json()
        except ValueError:
            body = {}
        if body is None:
            body = {}
        if not isinstance(body, dict) or not isinstance(body.get("sent", True), bool):
            return _refuse('expected {"sent": true|false}', 400)
        sent = body.get("sent", True)
        rows = await query_db("SELECT status FROM prospects WHERE id = ?", (prospect_id,))
        if not rows:
            return _refuse("unknown prospect", 404)
        current = rows[0].get("status") or "new"
        state = _state()
        await state.init_db()
        from sellbird.operator_identity import (
            OperatorIdentityError,
            read_primary_operator,
        )
        try:
            reviewer = read_primary_operator(state.db_path)
        except OperatorIdentityError:
            return _refuse("Primary operator configuration is invalid.")
        reviewer = reviewer or "you"
        key = MANUAL_SEND_KEY + prospect_id
        marked = bool(await state.get_setting(key))

        if sent:
            if marked:
                return {"success": True, "sent": True, "already": True}
            if current not in HAND_SENDABLE_STATUSES:
                # A reply, opt-out or close is never touched; neither is
                # someone Sellbird already emailed.
                return {"success": True, "sent": True, "status": current}
            # Allowed even when Sellbird can send: recording "I already emailed
            # them" can only ever stop Sellbird sending. Not once Sellbird has
            # approved or sent mail to them, though: that may be going out now.
            # The marker goes down FIRST: a drain that checks after this sees
            # it and cancels; one that checked before only holds an approved
            # row, which the check below then sees.
            await state.set_setting(key, current)
            if prospect_id in await _sellbird_committed_ids():
                await state.delete_setting(key)
                return _refuse("Sellbird has already approved or sent an email to this person. "
                               "Check the Outbox.")
            await state.update_prospect_status(prospect_id, "contacted")
            # Anything Sellbird had queued for them must not go out as well.
            changed = await state.cancel_pending_outbox_for_prospect(
                prospect_id, reason=HAND_SENT_REASON)
        else:
            if not marked:
                if current in HAND_SENDABLE_STATUSES:
                    return {"success": True, "sent": False}
                if current == "contacted":
                    # Setting them back would make Sellbird write and send again.
                    return _refuse("This wasn't marked as sent by hand here, so it stays sent.")
                return {"success": True, "sent": True, "status": current}
            if current != "contacted":
                # They replied, opted out or bounced since: that stands.
                return {"success": True, "sent": True, "status": current}
            previous = await state.get_setting(key) or "queued"
            await state.update_prospect_status(
                prospect_id, previous if previous in HAND_SENDABLE_STATUSES else "queued")
            await state.delete_setting(key)
            # What marking sent cancelled comes back for review, never straight out.
            changed = await state.restore_hand_cancelled_outbox(
                prospect_id, reason=HAND_SENT_REASON)
        if sent:
            # Open in Gmail adds today's footer; remember it as Sellbird's text.
            footer = _compliance_view()["footer"]
            await state.remember_footer_lines(footer.split("\n"))
        await state.log_action(
            action_type="manual_send" if sent else "manual_send_undone",
            agent="operator",
            details={
                "prospect_id": prospect_id, "outbox_items": changed,
                "reviewed_by": reviewer,
            },
        )
        return {"success": True, "sent": sent}
    except (ValueError, TypeError, OSError) as e:
        return JSONResponse({"success": False, "message": str(e)}, status_code=500)


@app.post("/api/outbox/{item_id}/reject")
async def outbox_reject(item_id: str, request: Request):
    if denied := _require_dashboard_user(request):
        return denied
    try:
        state = _state()
        await state.init_db()
        from sellbird.operator_identity import read_primary_operator
        reviewer = read_primary_operator(state.db_path) or "you"
        if not await state.reject_outbox_item(item_id, rejected_by=reviewer):
            return _refuse("That email is already sending or sent, so it can't be rejected.")
        return {"success": True}
    except (ValueError, TypeError, OSError) as e:
        return JSONResponse({"success": False, "message": str(e)}, status_code=500)


@app.post("/api/sending/{action}")
async def sending_toggle(action: str, request: Request):
    if action not in ("pause", "resume"):
        return JSONResponse({"success": False, "message": "unknown action"}, status_code=400)
    if action == "resume" and (denied := _require_dashboard_user(request)):
        return denied
    try:
        state = _state()
        await state.init_db()
        if action == "pause":
            await state.set_setting("sending_paused", "paused from dashboard")
        else:
            await state.set_setting("sending_paused", "")
            await state.set_setting("bounce_count", "0")
        return {"success": True}
    except (ValueError, TypeError, OSError) as e:
        return JSONResponse({"success": False, "message": str(e)}, status_code=500)


@app.get("/api/export/prospects.csv")
async def export_prospects(all: bool = False, min_score: int = 0, email_status: str = ""):
    """Sequencer-ready CSV download of the prospect list."""
    from sellbird.export import export_prospects_csv
    from sellbird.state import StateManager

    state = StateManager(db_path=_database_locator())
    try:
        await state.init_db()
        statuses = [s.strip() for s in email_status.split(",") if s.strip()] or None
        _, text = await export_prospects_csv(
            state, email_statuses=statuses, min_score=min_score, include_all=all,
        )
    except (ValueError, TypeError, OSError) as e:
        logger.warning("Prospect export failed: %s", e)
        text = ""
    return PlainTextResponse(
        text,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="prospects.csv"'},
    )


@app.get("/api/campaigns")
async def get_campaigns():
    rows = await query_db("SELECT * FROM campaigns ORDER BY created_at DESC LIMIT 100")
    sellbird_sends = await _sellbird_can_send()
    send_as = "" if sellbird_sends else _send_as()
    footer = _compliance_view()["footer"]
    committed = await _sellbird_committed_ids()
    hand_sent = await _hand_sent_ids()
    for row in rows:
        try:
            row["sequence"] = json.loads(row.get("sequence_json", "[]"))
        except (json.JSONDecodeError, TypeError):
            row["sequence"] = []
        try:
            row["prospect_ids"] = json.loads(row.get("prospect_ids_json", "[]"))
        except (json.JSONDecodeError, TypeError):
            row["prospect_ids"] = []
        # Who each draft goes to, so the UI can open it in the user's own mail client.
        ids = row["prospect_ids"]
        row["recipients"] = await query_db(
            f"SELECT id, email, first_name, last_name, company, title, status, email_status, "
            f"source, personalization_notes FROM prospects "
            f"WHERE id IN ({','.join('?' * len(ids))}) AND email != ''",
            tuple(ids),
        ) if ids else []
        row["send_as"] = send_as
        # A cold email sent by hand needs the same footer Sellbird adds.
        row["footer"] = footer
        for r in row["recipients"]:
            r["sent_by_hand"] = r["id"] in hand_sent
            # "I already emailed them": always recordable before Sellbird commits.
            r["can_mark_sent"] = (
                r["id"] not in hand_sent and r["id"] not in committed
                and (r.get("status") or "new") in HAND_SENDABLE_STATUSES
            )
            # The Gmail button: only when Sellbird can't send itself.
            r["can_send_by_hand"] = (
                r["can_mark_sent"] and not sellbird_sends
                and (r.get("email_status") or "guess") in HAND_SENDABLE_EMAIL
            )
    return rows


@app.get("/api/prospects/{prospect_id}/opt-out")
async def get_opt_out(prospect_id: str):
    """Why this person is opted out: the rule, the words and their message."""
    rows = await query_db("SELECT status FROM prospects WHERE id = ?", (prospect_id,))
    if not rows:
        return _refuse("unknown prospect", 404)
    status = rows[0].get("status") or "new"
    state = _state()
    await state.init_db()
    history = await state.opt_out_history(prospect_id)
    last = next((h for h in reversed(history) if h["action"] == "opt_out"), None)
    out = {
        "opted_out": status == "opted_out", "status": status, "recorded": bool(last),
        "at": None, "rule": None, "matched": "", "why": "", "message": "",
        "conversation_id": "", "history": history,
    }
    if last:
        out.update({k: last.get(k) or out[k] for k in
                    ("rule", "matched", "why", "message", "conversation_id")})
        out["at"] = last["at"]
    elif status == "opted_out" or history:
        # Opted out before Sellbird kept reasons (and maybe undone since):
        # show the last thing they wrote.
        for c in await query_db(
                "SELECT id, thread_json, updated_at FROM conversations "
                "WHERE prospect_id = ? ORDER BY updated_at DESC", (prospect_id,)):
            try:
                thread = json.loads(c.get("thread_json") or "[]")
            except (json.JSONDecodeError, TypeError):
                continue
            theirs = [m for m in thread if isinstance(m, dict) and m.get("sender") == "prospect"]
            if theirs:
                out.update(message=str(theirs[-1].get("content") or ""),
                           conversation_id=c["id"], at=theirs[-1].get("timestamp") or c.get("updated_at"))
                break
    return out


@app.post("/api/prospects/{prospect_id}/opt-out/undo")
async def undo_opt_out(prospect_id: str, request: Request):
    """The owner says this opt-out was a mistake. Needs {"confirm": true}."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or body.get("confirm") is not True:
        return _refuse('expected {"confirm": true}', 400)
    rows = await query_db("SELECT email FROM prospects WHERE id = ?", (prospect_id,))
    if not rows:
        return _refuse("unknown prospect", 404)
    state = _state()
    await state.init_db()
    history = await state.opt_out_history(prospect_id)
    last = next((h for h in reversed(history) if h["action"] == "opt_out"), {})
    try:
        undone = await state.undo_opt_out(prospect_id, details={
            "prospect_email": rows[0].get("email") or "",
            "previous_why": last.get("why", ""), "previous_at": last.get("at", "")})
    except PermissionError as exc:
        return _refuse(str(exc), 409)
    if not undone:
        return _refuse("This person isn't opted out.")
    return {"success": True, "status": "replied"}


@app.get("/api/offers/accepted")
async def get_offers_accepted():
    """People who said yes to your offer, newest first, with what the handoff
    (sellbird.handoff) answered, so you or your coding agent can deliver it."""
    rows = await query_db("""
        SELECT c.id AS conversation_id, c.status, c.updated_at, c.prospect_id,
               p.first_name, p.last_name, p.email, p.title, p.company, p.company_id
        FROM conversations c LEFT JOIN prospects p ON c.prospect_id = p.id
        WHERE c.intent = 'accepted_offer'
        ORDER BY c.updated_at DESC LIMIT 100
    """)
    for row in rows:
        done = await query_db("SELECT value FROM settings WHERE key = ?",
                              ("handoff:" + str(row.get("prospect_id") or ""),))
        try:
            row["handoff"] = json.loads(done[0]["value"]) if done else None
        except (TypeError, ValueError, KeyError):
            row["handoff"] = None
    return {"accepted": rows}


@app.get("/api/conversations")
async def get_conversations(awaiting: bool = False):
    from sellbird.operator_identity import (
        OperatorIdentityError,
        read_primary_operator,
    )

    state = _state()
    await state.init_db()
    try:
        primary_operator = read_primary_operator(state.db_path)
        operator_problem = ""
    except OperatorIdentityError:
        primary_operator = ""
        operator_problem = "Primary operator configuration is invalid."
    rows = await query_db("""
        SELECT c.*, p.first_name, p.last_name, p.email as prospect_email, p.phone,
               p.company,
               p.status as prospect_status
        FROM conversations c
        LEFT JOIN prospects p ON c.prospect_id = p.id
        WHERE c.status = 'needs_human'
           OR c.id IN (
               SELECT id FROM conversations
               WHERE status != 'needs_human'
               ORDER BY updated_at DESC LIMIT 100
           )
        ORDER BY CASE WHEN c.status = 'needs_human' THEN 0 ELSE 1 END,
                 c.updated_at DESC
    """)
    # The stored thread holds replies and Sellbird's answers; the cold emails
    # a reply answers live in the Outbox. Attach those (sent ones only) and
    # any answer still waiting for approval, so the page shows the exchange.
    pids = sorted({r["prospect_id"] for r in rows if r.get("prospect_id")})
    emails: dict[str, list] = {}
    if pids:
        for e in await query_db(
                "SELECT prospect_id, campaign_id, step, subject, body, sent_at FROM outbox "
                f"WHERE kind = 'sequence' AND status = 'sent' AND prospect_id IN ({_in(pids)}) "
                "ORDER BY sent_at", tuple(pids)):
            emails.setdefault(e.pop("prospect_id"), []).append(e)
    cids = [r["id"] for r in rows]
    drafts = {d.pop("conversation_id"): d for d in (await query_db(
        "SELECT id, conversation_id, subject, body, send_at FROM outbox "
        f"WHERE kind = 'reply' AND status = 'pending_review' AND conversation_id IN ({_in(cids)}) "
        "ORDER BY created_at", tuple(cids)) if cids else [])}
    handoffs = {}
    if cids:
        for action in await query_db(
            "SELECT details_json FROM actions WHERE action_type='sales_handoff_requested' "
            "AND json_extract(details_json, '$.conversation_id') IN "
            f"({_in(cids)}) ORDER BY created_at DESC",
            tuple(cids),
        ):
            try:
                details = json.loads(action.get("details_json") or "{}")
            except (json.JSONDecodeError, TypeError):
                continue
            conversation_id = str(details.get("conversation_id") or "")
            if conversation_id in cids and conversation_id not in handoffs:
                summary = details.get("summary")
                if isinstance(summary, dict):
                    handoffs[conversation_id] = summary
    for row in rows:
        try:
            row["thread"] = json.loads(row.get("thread_json", "[]"))
        except (json.JSONDecodeError, TypeError):
            row["thread"] = []
        # A prospect in two campaigns: show the sequence this reply answers.
        camp = row.get("campaign_id") or ""
        row["emails"] = [{k: v for k, v in e.items() if k != "campaign_id"}
                         for e in emails.get(row.get("prospect_id"), [])
                         if not camp or e.get("campaign_id") == camp]
        row["draft"] = drafts.get(row["id"])
        row["handoff"] = handoffs.get(row["id"])
        row["automation_state"] = await state.get_conversation_automation_state(row["id"])
        if row.get("status") == "needs_human":
            row["primary_operator"] = primary_operator
            row["operator_problem"] = operator_problem or (
                "" if primary_operator else "Primary operator identity is not configured.")
    if awaiting:
        rows += await _awaiting_reply()
    return rows


async def _awaiting_reply() -> list[dict]:
    """Prospects Sellbird emailed who haven't replied yet, shaped like a
    conversation so the tab can show every sent email, not only the ones
    that got an answer. Read-only: no conversation row is created, and the
    card moves to the real conversation the moment a reply arrives."""
    waiting: dict[str, dict] = {}
    # Only people still waiting: anyone whose company has a conversation (even
    # one past the tab's latest 100), a bounced address, or who's otherwise done
    # isn't. Bounded because this runs on every load of the tab.
    sent = await query_db(
        "SELECT o.prospect_id, o.step, o.subject, o.body, o.sent_at, "
        "p.first_name, p.last_name, p.email AS prospect_email, p.company, "
        "p.status AS prospect_status FROM outbox o "
        "JOIN prospects p ON p.id = o.prospect_id "
        "WHERE o.kind = 'sequence' AND o.status = 'sent' "
        "AND p.status NOT IN ('replied', 'opted_out', 'lost', 'meeting', 'closed') "
        "AND COALESCE(p.email_status, '') != 'invalid' "
        "AND NOT EXISTS (SELECT 1 FROM conversations c JOIN prospects q ON q.id = c.prospect_id "
        "WHERE q.id = p.id OR (q.company_id = p.company_id AND COALESCE(p.company_id, '') != '')) "
        "ORDER BY o.sent_at DESC LIMIT 2000")
    for e in reversed(sent):
        pid = e["prospect_id"]
        row = waiting.setdefault(pid, {
            "id": "awaiting-" + pid, "prospect_id": pid, "campaign_id": "",
            "channel": "email", "intent": "", "stage": "", "status": "awaiting_reply",
            "thread": [], "draft": None, "emails": [],
            "first_name": e.get("first_name") or "", "last_name": e.get("last_name") or "",
            "prospect_email": e.get("prospect_email") or "", "company": e.get("company") or "",
            "prospect_status": e.get("prospect_status") or "",
        })
        row["emails"].append({"step": e["step"], "subject": e["subject"],
                              "body": e["body"], "sent_at": e["sent_at"]})
        row["created_at"] = row.get("created_at") or e["sent_at"]
        row["updated_at"] = e["sent_at"]
    return sorted(waiting.values(), key=lambda r: r.get("updated_at") or "", reverse=True)


@app.post("/api/conversations/{convo_id}/status")
async def set_conversation_status(convo_id: str, request: Request):
    """Close a conversation, or hand one Sellbird escalated back to it.

    Sellbird answers new replies only on open conversations, so "open" means
    "Sellbird, carry on" and "closed" means it's done."""
    if denied := _require_dashboard_user(request):
        return denied
    try:
        data = await request.json()
    except ValueError:
        data = {}
    status = data.get("status") if isinstance(data, dict) else None
    if status not in ("open", "closed"):
        return JSONResponse({"success": False, "message": "status must be open or closed"},
                            status_code=400)
    rows = await query_db(
        """SELECT c.status,p.status AS prospect_status
           FROM conversations c LEFT JOIN prospects p ON p.id=c.prospect_id
           WHERE c.id=?""", (convo_id,))
    if not rows:
        return JSONResponse({"success": False, "message": "No such conversation."},
                            status_code=404)
    if status == "open" and rows[0].get("prospect_status") == "opted_out":
        return JSONResponse(
            {"success": False, "message": "Suppressed contacts cannot return to automation."},
            status_code=409)
    state = _state()
    from sellbird.operator_identity import (
        OperatorIdentityError,
        read_primary_operator,
    )
    try:
        reviewer = read_primary_operator(state.db_path)
    except OperatorIdentityError:
        return JSONResponse(
            {"success": False, "message": "Primary operator configuration is invalid."},
            status_code=409)
    automation_state = "new"
    if status == "open":
        await state.set_conversation_automation_state(
            convo_id, "new", actor="operator",
            reason="operator explicitly resumed automation", force=True,
        )
    else:
        await state.pause_conversation_automatic_replies(
            convo_id, "operator resolved the conversation")
        automation_state = (
            "suppressed" if rows[0].get("prospect_status") == "opted_out" else "resolved"
        )
        await state.set_conversation_automation_state(
            convo_id,
            automation_state,
            actor="operator", reason="operator resolved the conversation", force=True,
        )
    reviewer = reviewer or "you"
    await state.update_conversation(convo_id, status=status)
    details = {
        "conversation_id": convo_id, "from": rows[0]["status"], "to": status,
        "automation_state": automation_state,
    }
    if reviewer != "you":
        details["reviewed_by"] = reviewer
    await state.log_action("conversation_status", "dashboard", details)
    return {"success": True, "status": status}


@app.post("/api/conversations/{convo_id}/takeover")
async def take_over_conversation(convo_id: str, request: Request):
    if denied := _require_dashboard_user(request):
        return denied
    state = _state()
    await state.init_db()
    rows = await query_db(
        """SELECT c.status,p.status AS prospect_status
           FROM conversations c LEFT JOIN prospects p ON p.id=c.prospect_id
           WHERE c.id=?""", (convo_id,))
    if not rows:
        return JSONResponse({"success": False, "message": "No such conversation."},
                            status_code=404)
    if rows[0].get("prospect_status") == "opted_out":
        return JSONResponse(
            {"success": False, "message": "Suppressed contacts cannot return to automation."},
            status_code=409)
    await state.pause_conversation_automatic_replies(
        convo_id, "operator took control")
    await state.set_conversation_automation_state(
        convo_id, "awaiting_operator", actor="operator",
        reason="operator explicitly took control", force=True,
    )
    await state.update_conversation(convo_id, status="needs_human")
    await state.log_action(
        "conversation_takeover", "operator",
        {"conversation_id": convo_id, "from": rows[0]["status"],
         "to": "needs_human", "automation_state": "awaiting_operator"},
    )
    return {"success": True, "status": "needs_human"}


@app.get("/api/inbox")
async def list_inbox_api(
    folder: str = "inbox", q: str = "", unread: bool = False,
    limit: int = 100, offset: int = 0,
):
    """Search the durable inbox and report provider sync health."""
    state = _state()
    await state.init_db()
    limit = max(1, min(limit, 200))
    if folder == "sent":
        needle = q.strip()[:200]
        where = ["o.status='sent'"]
        args: list = []
        if needle:
            where.append("(o.to_email LIKE ? OR o.subject LIKE ? OR o.body LIKE ? OR p.company LIKE ?)")
            like = f"%{needle}%"
            args.extend((like, like, like, like))
        args.extend((limit, max(0, offset)))
        rows = await query_db(
            """SELECT o.id, o.mailbox_id, o.to_email AS from_email, o.to_email,
                      o.subject, o.body,
                      o.message_id, o.thread_ref, o.sent_at AS received_at, 1 AS is_read,
                      'sent' AS folder, o.prospect_id, p.first_name, p.last_name, p.company,
                      o.conversation_id
               FROM outbox o LEFT JOIN prospects p ON p.id=o.prospect_id
               WHERE """ + " AND ".join(where) +
            " ORDER BY o.sent_at DESC LIMIT ? OFFSET ?", tuple(args))
    elif folder in ("inbox", "archived", "needs_attention"):
        rows = await state.list_inbox_messages(
            folder=folder, query=q, unread=unread, limit=limit, offset=offset)
    else:
        return JSONResponse({"error": "folder must be inbox, sent, archived, or needs_attention"},
                            status_code=400)
    counts = await query_db(
        """SELECT
             SUM(CASE WHEN folder='inbox' AND is_read=0 THEN 1 ELSE 0 END) AS unread,
             SUM(CASE WHEN folder='needs_attention' THEN 1 ELSE 0 END) AS needs_attention,
             SUM(CASE WHEN folder='archived' THEN 1 ELSE 0 END) AS archived
           FROM inbox_messages""")
    return {
        "messages": rows,
        "counts": counts[0] if counts else {"unread": 0, "needs_attention": 0, "archived": 0},
        "sync_runs": await state.latest_inbox_sync_runs(10),
    }


@app.post("/api/inbox/sync")
async def sync_inbox_api(safety_only: bool = False):
    """Sync configured mailboxes using existing providers; never sends or classifies."""
    from sellbird.agents.handler import Handler
    from sellbird.config import load_config, load_env, sending_mode_of
    from sellbird.integrations.mail_provider import get_mail_provider
    from sellbird.mailboxes import load_inboxes
    from sellbird.operator_center import (
        analyze_inbox_message,
        automatic_reply_allowed,
        automatic_reply_capacity_available,
        automation_allowed,
        controls,
        reply_mode_status,
        stage_inbox_reply,
        sync_provider,
    )

    state = _state()
    await state.init_db()
    current = await controls(state)
    reply_mode = await reply_mode_status(state)
    if not await automation_allowed(state, "inbox_synchronization"):
        return JSONResponse({"success": False, "message": "Inbox sync is paused."},
                            status_code=409)
    try:
        config = load_config(str(_resolve_config_file()))
        env = load_env()
        main_provider = get_mail_provider(config, env)
        inboxes = await load_inboxes(state, config, env, main_provider)
        readers = inboxes.readers()
        if not readers:
            return JSONResponse(
                {"success": False, "message": "No connected native mailbox is available."},
                status_code=409,
            )
        reports = []
        total = 0
        auto_processing = (
            not safety_only
            and
            await automation_allowed(state, "claude_email_analysis")
            and sending_mode_of(config.channels.email) != "manual"
        )
        if auto_processing:
            from sellbird.ai_cost_control import CostControlManager
            from sellbird.brain import Brain
            brain = Brain(state, config.brain)
            brain.budget_manager = CostControlManager(state)
        else:
            brain = None
        safety_handler = Handler(brain, state, config, env)
        for inbox in readers:
            if inbox.provider is None:
                continue
            report = await sync_provider(
                state, inbox.provider, inbox.id,
                on_message=lambda message, message_id, inbox_id=inbox.id: (
                    safety_handler._process_inbox_safety(
                        message, message_id, inbox_id
                    )
                ),
            )
            total += report["received"]
            if report["status"] == "completed" and brain is not None:
                for message_id in report.get("message_ids", []):
                    try:
                        analysis = await analyze_inbox_message(
                            state, message_id, brain, config, automatic=True)
                        if analysis["draft_reply"]:
                            auto_send = (
                                reply_mode["mode"] == "guarded_automation"
                                and analysis.get("review", {}).get("decision") == "PASS"
                                and await automatic_reply_allowed(
                                    state, analysis["category"])
                                and await automation_allowed(
                                    state, "claude_automatic_replies")
                                and await automation_allowed(state, "outbound_email_sending")
                                and sending_mode_of(config.channels.email) == "automatic"
                                and config.channels.email.provider != "instantly"
                                and analysis["category"] not in current["approval_categories"]
                                and bool((await state.get_inbox_message(message_id) or {}).get(
                                    "prospect_id"))
                                and await automatic_reply_capacity_available(
                                    state, current["max_auto_replies_per_day"])
                            )
                            outbox_id = await stage_inbox_reply(
                                state, message_id, analysis["draft_reply"],
                                approved_by="autopilot" if auto_send else "",
                                category=analysis["category"],
                            )
                            analysis["outbox_id"] = outbox_id
                            await state.update_inbox_message(
                                message_id,
                                analysis_json=json.dumps(analysis, ensure_ascii=False),
                            )
                    except Exception as exc:
                        logger.exception("Claude inbox processing failed")
                        await state.update_inbox_message(
                            message_id, folder="needs_attention")
                        await state.log_action(
                            "claude_email_escalation", "operator_center",
                            {"message_id": message_id, "reason": type(exc).__name__},
                        )
            reports.append({k: v for k, v in report.items()
                            if k not in ("message_ids",)})
        if not reports:
            return JSONResponse(
                {"success": False, "message": "No connected native mailbox is available."},
                status_code=409,
            )
        return {"success": all(r["status"] == "completed" for r in reports),
                "received": total, "mailboxes": reports}
    except Exception as exc:
        logger.exception("Inbox sync could not start")
        await state.record_inbox_sync(
            "", status="failed", error=f"{type(exc).__name__}: {exc}")
        return JSONResponse(
            {"success": False, "message": f"Inbox sync failed: {type(exc).__name__}"},
            status_code=503,
        )


@app.get("/api/inbox/{message_id}")
async def get_inbox_message_api(message_id: str):
    state = _state()
    await state.init_db()
    message = await state.get_inbox_message(message_id)
    if not message:
        rows = await query_db(
            """SELECT o.id, o.mailbox_id, o.to_email AS from_email, o.to_email,
                      o.subject, o.body,
                      o.message_id, o.in_reply_to, o.thread_ref, o.sent_at AS received_at,
                      1 AS is_read, 'sent' AS folder, o.prospect_id, o.conversation_id,
                      p.first_name, p.last_name, p.company, p.email AS prospect_email
               FROM outbox o LEFT JOIN prospects p ON p.id=o.prospect_id
               WHERE o.id=? AND o.status='sent'""",
            (message_id,),
        )
        message = rows[0] if rows else None
        if message:
            message["analysis"] = {}
            message["headers"] = {}
    if not message:
        return JSONResponse({"error": "message not found"}, status_code=404)
    conversation_id = message.get("conversation_id")
    if conversation_id:
        conversation = await state.get_conversation(conversation_id)
        if conversation:
            message["conversation_history"] = [
                item.model_dump(mode="json") for item in conversation.thread
            ]
        else:
            message["conversation_history"] = []
    else:
        message["conversation_history"] = []
    return message


@app.post("/api/inbox/{message_id}/state")
async def update_inbox_message_api(message_id: str, request: Request):
    state = _state()
    await state.init_db()
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or set(body) - {"folder", "is_read"}:
        return JSONResponse({"success": False, "message": "expected folder and/or is_read"},
                            status_code=400)
    try:
        if not await state.update_inbox_message(message_id, **body):
            return JSONResponse({"success": False, "message": "message not found"},
                                status_code=404)
    except ValueError as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=400)
    await state.log_action("inbox_message_state", "dashboard",
                           {"message_id": message_id, **body})
    return {"success": True}


@app.post("/api/inbox/{message_id}/retry")
async def retry_inbox_safety_api(message_id: str):
    state = _state()
    await state.init_db()
    if not await state.reset_inbox_message_processing(message_id):
        message = await state.get_inbox_message(message_id)
        if not message:
            return JSONResponse({"success": False, "message": "message not found"},
                                status_code=404)
        return JSONResponse(
            {"success": False, "message": "message is already processed or cannot be retried"},
            status_code=409,
        )
    await state.update_inbox_message(message_id, folder="needs_attention")
    await state.log_action("inbox_safety_retry_requested", "dashboard",
                           {"message_id": message_id})
    return {"success": True}


@app.post("/api/inbox/{message_id}/analyze")
async def analyze_inbox_message_api(message_id: str):
    from sellbird.brain import Brain
    from sellbird.config import load_config
    from sellbird.operator_center import analyze_inbox_message, stage_inbox_reply

    state = _state()
    await state.init_db()
    config = load_config(str(_resolve_config_file()))
    try:
        result = await analyze_inbox_message(
            state, message_id, Brain(state, config.brain), config)
        if (result["draft_reply"]
                and result.get("review", {}).get("decision") != "REJECT"):
            result["outbox_id"] = await stage_inbox_reply(
                state, message_id, result["draft_reply"], category=result["category"])
            await state.update_inbox_message(
                message_id, analysis_json=json.dumps(result, ensure_ascii=False))
        return {"success": True, "analysis": result}
    except LookupError as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=404)
    except Exception as exc:
        logger.exception("Claude inbox analysis failed")
        return JSONResponse(
            {"success": False, "message": f"Analysis failed: {type(exc).__name__}"},
            status_code=503,
        )


@app.post("/api/inbox/{message_id}/reply")
async def stage_inbox_reply_api(message_id: str, request: Request):
    from sellbird.operator_center import stage_inbox_reply

    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("body"), str):
        return JSONResponse({"success": False, "message": "reply body is required"},
                            status_code=400)
    state = _state()
    await state.init_db()
    try:
        item_id = await stage_inbox_reply(state, message_id, body["body"])
        return {"success": True, "outbox_id": item_id}
    except LookupError as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=400)


@app.post("/api/inbox/{message_id}/reply/preview")
async def preview_inbox_reply_api(message_id: str, request: Request):
    if denied := _require_dashboard_user(request):
        return denied
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("body"), str):
        return JSONResponse({"success": False, "message": "reply body is required"},
                            status_code=400)

    from sellbird import outreach
    from sellbird.config import load_config, load_env, sending_mode_of
    from sellbird.integrations.mail_provider import get_mail_provider
    from sellbird.integrations.smtp_mail import reply_references
    from sellbird.operator_center import stage_inbox_reply
    from sellbird.operator_identity import (
        OperatorIdentityError,
        read_primary_operator,
    )

    state = _state()
    await state.init_db()
    try:
        operator = read_primary_operator(state.db_path)
    except OperatorIdentityError:
        return JSONResponse(
            {"success": False, "message": "Primary operator configuration is invalid."},
            status_code=409,
        )
    if not operator:
        return JSONResponse(
            {"success": False, "message": "Primary operator identity is not configured."},
            status_code=409,
        )
    try:
        item_id = await stage_inbox_reply(state, message_id, body["body"])
        item = await state.get_outbox_item(item_id)
        if not item:
            raise RuntimeError("staged reply could not be loaded")
        if item["status"] != "pending_review":
            return JSONResponse(
                {"success": False, "message": "This reply already has an outbound attempt.",
                 "status": item["status"]},
                status_code=409,
            )
        config = load_config(str(_resolve_config_file()))
        env = load_env()
        provider = get_mail_provider(config, env)
        if provider is None or provider.name != "smtp":
            return JSONResponse(
                {"success": False, "message": "The configured email provider is not SMTP."},
                status_code=409,
            )
        inbound = await state.get_inbox_message(message_id)
        if not inbound:
            return JSONResponse(
                {"success": False, "message": "The source inbox message is no longer available."},
                status_code=404,
            )
        references = reply_references(inbound)
        preview = provider.prepare_message(
            item["to_email"], item["subject"], item["body"],
            item_id=item_id, in_reply_to=item["in_reply_to"],
            references=references,
        )
        text_part = preview.get_body(preferencelist=("plain",))
        preview_text = text_part.get_content() if text_part else item["body"]
        blocked = []
        if not config.channels.email.enabled:
            blocked.append("Email sending is disabled.")
        if not config.channels.email.require_approval:
            blocked.append("Manual approval must remain enabled.")
        if sending_mode_of(config.channels.email) == "automatic":
            blocked.append("Automatic sending is enabled; switch to a manual mode first.")
        if not provider.is_configured():
            blocked.append("SMTP is not configured.")
        problem = await outreach.outbox_approval_problem(state, config, item)
        if problem:
            blocked.append(problem)
        prospect = await state.get_prospect(item["prospect_id"])
        blocked.extend(await outreach.eligibility_problems(
            state, config, prospect, item=item))
        problem = await outreach.mailbox_problem(state, config)
        if problem:
            blocked.append(problem)
        if not item.get("in_reply_to") or not references:
            blocked.append("The inbound message has no usable Message-ID for a threaded reply.")
        problem = outreach.sender_problem(provider, config)
        if problem:
            blocked.append(problem)
        if await state.get_setting("sending_paused"):
            blocked.append("The sending kill switch is active.")
        from sellbird.operator_center import automation_allowed
        if not await automation_allowed(state, "outbound_email_sending"):
            blocked.append("Pause All is active or outbound sending is disabled.")
        return {
            "success": True,
            "outbox_id": item_id,
            "updated_at": item["updated_at"],
            "to": item["to_email"],
            "subject": item["subject"],
            "body": preview_text,
            "message_id": str(preview["Message-ID"]),
            "in_reply_to": str(preview["In-Reply-To"] or ""),
            "references": str(preview["References"] or ""),
            "can_send": not blocked,
            "blocked_reasons": list(dict.fromkeys(blocked)),
            "approved_by": operator,
        }
    except LookupError as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=400)
    except Exception as exc:
        logger.exception("Inbox reply preview failed")
        return JSONResponse(
            {"success": False, "message": f"Reply preview failed: {type(exc).__name__}"},
            status_code=503,
        )


@app.post("/api/outbox/{item_id}/send")
async def send_reviewed_reply_api(item_id: str, request: Request):
    if denied := _require_dashboard_user(request):
        return denied
    from sellbird import outreach
    from sellbird.config import load_config, load_env, sending_mode_of
    from sellbird.integrations.mail_provider import get_mail_provider
    from sellbird.operator_center import automation_allowed
    from sellbird.operator_identity import (
        OperatorIdentityError,
        read_primary_operator,
    )

    state = _state()
    await state.init_db()
    item = await state.get_outbox_item(item_id)
    if not item:
        return JSONResponse({"success": False, "message": "Outbox item not found."},
                            status_code=404)
    if item.get("kind") != "reply" or not str(item.get("campaign_id") or "").startswith("inbox:"):
        return JSONResponse({"success": False, "message": "Only reviewed inbox replies can be sent here."},
                            status_code=400)
    if item["status"] != "pending_review":
        return JSONResponse(
            {"success": False, "message": "This reply is no longer awaiting review.",
             "status": item["status"]},
            status_code=409,
        )
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or body.get("expected_updated_at") != item.get("updated_at"):
        return JSONResponse(
            {"success": False, "message": "The reply changed after preview; preview it again."},
            status_code=409,
        )
    try:
        operator = read_primary_operator(state.db_path)
    except OperatorIdentityError:
        return JSONResponse(
            {"success": False, "message": "Primary operator configuration is invalid."},
            status_code=409,
        )
    if not operator:
        return JSONResponse(
            {"success": False, "message": "Primary operator identity is not configured."},
            status_code=409,
        )
    try:
        config = load_config(str(_resolve_config_file()))
        env = load_env()
        provider = get_mail_provider(config, env)
        if provider is None or provider.name != "smtp":
            return JSONResponse(
                {"success": False, "message": "The configured email provider is not SMTP."},
                status_code=409,
            )
        if (not config.channels.email.enabled
                or not config.channels.email.require_approval
                or sending_mode_of(config.channels.email) == "automatic"):
            return JSONResponse(
                {"success": False, "message": "Email must remain enabled with manual approval."},
                status_code=409,
            )
        if not provider.is_configured():
            return JSONResponse({"success": False, "message": "SMTP is not configured."},
                                status_code=409)
        problem = await outreach.outbox_approval_problem(state, config, item)
        if problem:
            return JSONResponse({"success": False, "message": problem}, status_code=409)
        prospect = await state.get_prospect(item["prospect_id"])
        eligibility = await outreach.eligibility_problems(
            state, config, prospect, item=item)
        mailbox_problem = await outreach.mailbox_problem(state, config)
        if mailbox_problem:
            eligibility.append(mailbox_problem)
        if eligibility:
            return JSONResponse(
                {"success": False, "message": "; ".join(dict.fromkeys(eligibility))[:500]},
                status_code=409,
            )
        inbound_id = str(item.get("campaign_id") or "").removeprefix("inbox:")
        inbound = await state.get_inbox_message(inbound_id) if inbound_id else None
        if not inbound or not item.get("in_reply_to") or not inbound.get("message_id"):
            return JSONResponse(
                {"success": False,
                 "message": "The original message lacks a usable Message-ID for a threaded reply."},
                status_code=409,
            )
        problem = outreach.sender_problem(provider, config)
        if problem:
            return JSONResponse({"success": False, "message": problem}, status_code=409)
        if (await state.get_setting("sending_paused")
                or not await automation_allowed(state, "outbound_email_sending")):
            return JSONResponse(
                {"success": False, "message": "Pause All or the sending kill switch is active."},
                status_code=409,
            )
        approved = await state.approve_outbox(item_id, approved_by=operator)
        if approved != 1:
            return JSONResponse(
                {"success": False, "message": "The reply was already approved or changed."},
                status_code=409,
            )
        from sellbird.agents.sender import Sender
        sender = Sender(None, state, config, env)
        await sender._drain_due(item_id=item_id)
        result = await state.get_outbox_item(item_id)
        if result and result["status"] == "sent":
            return {
                "success": True,
                "status": "sent",
                "sent_at": result.get("sent_at"),
                "message_id": result.get("message_id"),
            }
        if result and result["status"] == "failed":
            from sellbird.state import MAYBE_SENT_PREFIX
            uncertain = str(result.get("error") or "").startswith(MAYBE_SENT_PREFIX)
            return JSONResponse(
                {"success": False, "status": "failed", "uncertain": uncertain,
                 "message": ("Delivery may have occurred; check the Sent folder. "
                             "This message will not be retried.")
                 if uncertain else "The reply was not sent. Review its Outbox status."},
                status_code=502,
            )
        hold_reason = str(result.get("error") or "") if result else ""
        if result and result["status"] == "approved":
            returned = await state.return_reply_to_review(
                item_id, approved_by=operator,
                reason="The explicit send action did not reach the mail transport; review and click Send again.",
            )
            if returned:
                result = await state.get_outbox_item(item_id)
        return JSONResponse(
            {"success": False, "status": result.get("status") if result else "missing",
             "message": ("The reply was not sent. " + hold_reason[:300])
             if hold_reason else
             "The reply was not sent. Check Pause All, the kill switch, and Outbox holds."},
            status_code=409,
        )
    except Exception as exc:
        logger.exception("Operator reply send failed")
        return JSONResponse(
            {"success": False, "message": f"Reply send failed: {type(exc).__name__}"},
            status_code=503,
        )


@app.get("/api/operator/status")
async def get_operator_status_api():
    from sellbird.operator_center import (
        automation_status,
        policy_revision,
        reply_mode_status,
    )
    from sellbird.operator_identity import (
        OperatorIdentityError,
        read_primary_operator,
    )

    state = _state()
    await state.init_db()
    try:
        primary_operator = read_primary_operator(state.db_path)
        operator_problem = ""
    except OperatorIdentityError:
        primary_operator = ""
        operator_problem = "Primary operator configuration is invalid."
    status = await automation_status(state)
    in_flight = await query_db(
        "SELECT COUNT(*) AS n FROM outbox WHERE status='sending'")
    status.update({
        "sending_kill_switch": bool(await state.get_setting("sending_paused")),
        "in_flight_sends": in_flight[0]["n"] if in_flight else 0,
        "reply_autonomy": await reply_mode_status(state),
        "policy_revision": await policy_revision(state),
        "delivery_feedback": await state.recent_delivery_feedback(window_days=30),
        "primary_operator": {
            "name": primary_operator,
            "configured": bool(primary_operator),
            "problem": operator_problem,
        },
        "handoff_notification": {
            "status": "not_configured",
            "operator_name": "",
            "channel": "",
            "destination": "",
            "verified": False,
        },
    })
    remote = await state.get_setting("operator_center.instantly_pause")
    if remote:
        try:
            status["instantly_pause"] = json.loads(remote)
        except (TypeError, json.JSONDecodeError):
            raise RuntimeError("Instantly pause record is corrupt; refusing to guess")
    else:
        status["instantly_pause"] = None
    return status


@app.post("/api/operator/reply-mode")
async def set_operator_reply_mode_api(request: Request):
    if denied := _require_dashboard_user(request):
        return denied
    from sellbird.config import load_config, sending_mode_of
    from sellbird.integrations.mail_provider import NATIVE_PROVIDERS
    from sellbird.operator_center import (
        GUARDED_REPLY_CATEGORIES,
        automation_allowed,
        automation_status,
        controls,
        reset_reply_pilot,
        set_reply_mode,
    )

    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"success": False, "message": "invalid reply-mode action"},
                            status_code=400)
    state = _state()
    await state.init_db()
    from sellbird.operator_identity import (
        OperatorIdentityError,
        read_primary_operator,
    )
    try:
        read_primary_operator(state.db_path)
    except OperatorIdentityError:
        return JSONResponse(
            {"success": False, "message": "Primary operator configuration is invalid."},
            status_code=409)
    try:
        if set(body) == {"action", "confirmation"} and body["action"] == "reset_pilot":
            mode = await reset_reply_pilot(state, confirmation=body["confirmation"])
            return {"success": True, "reply_mode": mode}
        if set(body) != {"mode", "confirmation"}:
            return JSONResponse(
                {"success": False, "message": "mode and confirmation are required"},
                status_code=400,
            )
        requested_mode = body["mode"]
        if requested_mode == "guarded_automation":
            current = await controls(state)
            if (await automation_status(state))["pause_all"]:
                return JSONResponse(
                    {"success": False, "message": "Disable Pause All before enabling guarded automation."},
                    status_code=409,
                )
            config = load_config(str(_resolve_config_file()))
            if (not config.channels.email.enabled
                    or config.channels.email.provider not in NATIVE_PROVIDERS
                    or sending_mode_of(config.channels.email) != "automatic"):
                return JSONResponse(
                    {"success": False,
                     "message": "Guarded automation requires an enabled native mailbox and Automatic Sending mode."},
                    status_code=409,
                )
            if (not current["auto_processing_enabled"] or not current["auto_reply_enabled"]
                    or not (set(current["allowed_categories"]) & GUARDED_REPLY_CATEGORIES)
                    or not await automation_allowed(state, "outbound_email_sending")
                    or not await automation_allowed(state, "claude_email_analysis")
                    or not await automation_allowed(state, "claude_automatic_replies")):
                return JSONResponse(
                    {"success": False,
                     "message": "Enable the separate analysis, automatic-reply, outbound permissions and at least one guarded category first."},
                    status_code=409,
                )
        result = await set_reply_mode(
            state, requested_mode, confirmation=body["confirmation"])
        return {"success": True, "reply_mode": result}
    except ValueError as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=400)
    except Exception as exc:
        logger.exception("Could not change reply autonomy mode")
        return JSONResponse(
            {"success": False, "message": f"Could not change reply mode: {type(exc).__name__}"},
            status_code=503,
        )


@app.post("/api/operator/automations")
async def set_operator_automation_api(request: Request):
    if denied := _require_dashboard_user(request):
        return denied
    from sellbird.config import load_config, sending_mode_of
    from sellbird.operator_center import (
        set_automation,
        set_global_pause,
    )

    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or set(body) - {"action", "name", "enabled"}:
        return JSONResponse({"success": False, "message": "invalid operator control"},
                            status_code=400)

    state = _state()
    await state.init_db()
    from sellbird.operator_identity import (
        OperatorIdentityError,
        read_primary_operator,
    )
    try:
        primary_operator = read_primary_operator(state.db_path)
    except OperatorIdentityError:
        return JSONResponse(
            {"success": False, "message": "Primary operator configuration is invalid."},
            status_code=409)
    action = body.get("action")
    if action in ("pause_all", "resume") and set(body) == {"action"}:
        status = await set_global_pause(state, action == "pause_all")
        remote_result = None
        if action == "pause_all":
            try:
                config = load_config(str(_resolve_config_file()))
            except (ValueError, TypeError, OSError) as exc:
                return JSONResponse({
                    "success": False, "local_paused": True,
                    "message": f"Local Pause All is active; provider state could not be checked ({type(exc).__name__}).",
                }, status_code=503)
            if config.channels.email.provider == "instantly":
                from sellbird.config import load_env
                from sellbird.integrations.instantly import InstantlyClient

                campaigns = await state.get_campaigns_by_status("active")
                campaign_ids = sorted({
                    campaign.instantly_campaign_id for campaign in campaigns
                    if campaign.instantly_campaign_id
                })
                client = InstantlyClient(
                    load_env().instantly_api_key, config=config, state=state)
                paused_ids, failed_ids = [], []
                for campaign_id in campaign_ids:
                    try:
                        result = await client.pause_campaign(campaign_id)
                    except ValueError:
                        result = None
                    (paused_ids if isinstance(result, dict) else failed_ids).append(campaign_id)
                remote_result = {
                    "provider": "instantly",
                    "paused_campaign_ids": paused_ids,
                    "failed_campaign_ids": failed_ids,
                    "resume_requires_external_action": True,
                }
                await state.set_setting(
                    "operator_center.instantly_pause",
                    json.dumps(remote_result, sort_keys=True),
                )
                await state.log_action(
                    "operator_remote_campaign_pause", "dashboard",
                    {"provider": "instantly", "paused": len(paused_ids),
                     "failed": len(failed_ids), "result": "completed" if not failed_ids else "partial"},
                )
                status["instantly_pause"] = remote_result
                if failed_ids:
                    return JSONResponse({
                        "success": False, "local_paused": True,
                        "message": "Local automations are paused, but one or more remote campaigns could not be confirmed paused. Check Instantly and pause them there.",
                        "status": status,
                    }, status_code=503)
        if action == "resume":
            remote_result = status.get("instantly_pause")
            if remote_result and remote_result.get("paused_campaign_ids"):
                return {
                    "success": True, "status": status,
                    "message": "Local automations resumed. Instantly campaigns remain paused; resume those manually in Instantly after reviewing them.",
                }
        return {
            "success": True, "status": status,
            "message": ("Pause All is active." if action == "pause_all"
                        else "Local automations resumed."),
            "remote": remote_result,
        }

    if (set(body) != {"name", "enabled"}
            or not isinstance(body.get("name"), str)
            or not isinstance(body.get("enabled"), bool)):
        return JSONResponse({"success": False, "message": "name and enabled are required"},
                            status_code=400)
    name = body["name"]
    if (primary_operator and body["enabled"]
            and name in ("claude_automatic_replies", "follow_up_automation")):
        return JSONResponse(
            {"success": False,
             "message": "Single-operator mode requires manual replies and keeps follow-ups disabled."},
            status_code=409,
        )
    if name in ("claude_email_analysis", "claude_automatic_replies") and body["enabled"]:
        try:
            config = load_config(str(_resolve_config_file()))
        except (ValueError, TypeError, OSError) as exc:
            return JSONResponse({"success": False,
                                 "message": f"Cannot read config: {type(exc).__name__}"},
                                status_code=409)
        mode = sending_mode_of(config.channels.email)
        if name == "claude_email_analysis" and mode == "manual":
            return JSONResponse(
                {"success": False,
                 "message": "Manual mode only analyzes messages when you request it."},
                status_code=409,
            )
        if name == "claude_automatic_replies" and mode != "automatic":
            return JSONResponse(
                {"success": False, "message": "Automatic replies require Automatic Sending mode."},
                status_code=409,
            )
        if (name == "claude_automatic_replies"
                and config.channels.email.provider == "instantly"):
            return JSONResponse(
                {"success": False,
                 "message": "Instantly replies are outside the local Outbox and send gates."},
                status_code=409,
            )
    try:
        status = await set_automation(state, name, body["enabled"])
    except ValueError as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=400)
    return {"success": True, "status": status}


@app.get("/api/project-files")
async def list_project_files_api():
    from sellbird.project_files import project_file_sources

    state = _state()
    await state.init_db()
    return {"sources": await project_file_sources(state)}


@app.post("/api/project-files/index")
async def index_project_files_api():
    from sellbird.project_files import index_project_files

    state = _state()
    await state.init_db()
    try:
        return {"success": True, **await index_project_files(state)}
    except Exception as exc:
        logger.exception("Project file indexing failed")
        await state.log_action(
            "project_file_index", "project_files",
            {"result": "failed", "error": type(exc).__name__},
        )
        return JSONResponse(
            {"success": False, "message": f"Project file index failed: {type(exc).__name__}"},
            status_code=503,
        )


@app.get("/api/project-files/read")
async def read_project_file_api(path: str):
    from sellbird.project_files import ProjectFileError, read_indexed_file

    state = _state()
    await state.init_db()
    try:
        return await read_indexed_file(state, path)
    except ProjectFileError as exc:
        await state.log_action(
            "project_file_access_blocked", "project_files",
            {"result": "blocked", "reason": str(exc)[:120]},
        )
        return JSONResponse({"error": str(exc)}, status_code=400)


@app.get("/api/project-files/search")
async def search_project_files_api(q: str):
    from sellbird.project_files import ProjectFileError, search_project_files

    state = _state()
    await state.init_db()
    try:
        return {"results": await search_project_files(state, q)}
    except ProjectFileError as exc:
        await state.log_action(
            "project_file_access_blocked", "project_files",
            {"result": "blocked", "reason": str(exc)[:120]},
        )
        return JSONResponse({"error": str(exc)}, status_code=400)


@app.post("/api/project-files/summarize")
async def summarize_project_files_api(request: Request):
    from sellbird.brain import Brain
    from sellbird.config import load_config
    from sellbird.operator_center import automation_allowed
    from sellbird.project_files import ProjectFileError, summarize_project_files

    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or set(body) != {"question"}:
        return JSONResponse({"success": False, "message": "question is required"},
                            status_code=400)
    state = _state()
    await state.init_db()
    if not await automation_allowed(state, "project_file_access"):
        await state.log_action(
            "project_file_access_blocked", "project_files",
            {"result": "blocked", "reason": "project-file permission disabled or Pause All active"},
        )
        return JSONResponse(
            {"success": False, "message": "Claude project-file access is paused by operator controls."},
            status_code=403,
        )
    try:
        config = load_config(str(_resolve_config_file()))
        result = await summarize_project_files(
            state, Brain(state, config.brain), body["question"])
        return {"success": True, **result}
    except ProjectFileError as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=400)
    except Exception as exc:
        logger.exception("Project file summary failed")
        await state.log_action(
            "project_file_summary", "project_files",
            {"result": "failed", "error": type(exc).__name__},
        )
        return JSONResponse(
            {"success": False, "message": f"Project summary failed: {type(exc).__name__}"},
            status_code=503,
        )


@app.get("/api/operator/controls")
async def get_operator_controls_api():
    from sellbird.operator_center import (
        CATEGORIES,
        GUARDED_REPLY_CATEGORIES,
        HUMAN_ONLY,
        automation_status,
        controls,
        policy_revision,
        reply_mode_status,
    )

    state = _state()
    await state.init_db()
    current = await controls(state)
    automations = (await automation_status(state))["automations"]
    return {
        "controls": current,
        "reply_autonomy": await reply_mode_status(state),
        "policy_revision": await policy_revision(state),
        "categories": list(CATEGORIES),
        "always_requires_human": sorted(HUMAN_ONLY),
        "guarded_categories": sorted(GUARDED_REPLY_CATEGORIES),
        "permissions": {
            "read_inbox": current["inbox_sync_enabled"],
            "classify_messages": current["auto_processing_enabled"],
            "draft_replies": current["auto_processing_enabled"],
            "automatic_replies_enabled": current["auto_reply_enabled"],
            "read_project_files": automations["project_file_access"]["effective"],
            "automatic_replies_bypass_gates": False,
            "edit_safety_rules": False, "change_global_send_limits": False,
            "read_secrets": False,
        },
    }


@app.get("/api/operator/scope-pause")
async def get_operator_scope_pause_api(scope: str, scope_id: str):
    from sellbird.operator_center import scope_pause_status

    state = _state()
    await state.init_db()
    try:
        return await scope_pause_status(state, scope, scope_id)
    except ValueError as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=400)


@app.post("/api/operator/scope-pause")
async def set_operator_scope_pause_api(request: Request):
    if denied := _require_dashboard_user(request):
        return denied
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or set(body) - {"scope", "scope_id", "paused", "reason"}:
        return JSONResponse({"success": False, "message": "invalid scoped pause action"},
                            status_code=400)
    if not {"scope", "scope_id", "paused"}.issubset(body):
        return JSONResponse(
            {"success": False, "message": "scope, scope_id and paused are required"},
            status_code=400,
        )
    state = _state()
    await state.init_db()
    from sellbird.operator_identity import (
        OperatorIdentityError,
        read_primary_operator,
    )
    try:
        actor = read_primary_operator(state.db_path)
    except OperatorIdentityError:
        return JSONResponse(
            {"success": False, "message": "Primary operator configuration is invalid."},
            status_code=409)
    from sellbird.operator_center import set_scope_pause

    try:
        return await set_scope_pause(
            state, body["scope"], body["scope_id"], body["paused"],
            reason=body.get("reason", ""), actor=actor,
        )
    except ValueError as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=400)
    except Exception as exc:
        logger.exception("Could not change scoped communication pause")
        return JSONResponse(
            {"success": False, "message": f"Could not change scoped pause: {type(exc).__name__}"},
            status_code=503,
        )


@app.post("/api/operator/controls")
async def set_operator_controls_api(request: Request):
    if denied := _require_dashboard_user(request):
        return denied
    from sellbird.config import load_config, sending_mode_of
    from sellbird.operator_center import update_controls

    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"success": False, "message": "settings must be an object"},
                            status_code=400)
    from sellbird.operator_identity import (
        OperatorIdentityError,
        read_primary_operator,
    )
    try:
        read_primary_operator(_state().db_path)
    except OperatorIdentityError:
        return JSONResponse(
            {"success": False, "message": "Primary operator configuration is invalid."},
            status_code=409)
    if body.get("auto_reply_enabled") is True or body.get("auto_processing_enabled") is True:
        try:
            config = load_config(str(_resolve_config_file()))
        except (ValueError, TypeError, OSError) as exc:
            return JSONResponse({"success": False, "message": f"Cannot read config: {type(exc).__name__}"},
                                status_code=409)
        mode = sending_mode_of(config.channels.email)
        if body.get("auto_processing_enabled") is True and mode == "manual":
            return JSONResponse(
                {"success": False,
                 "message": "Manual mode only processes messages when you request analysis."},
                status_code=409,
            )
        if body.get("auto_reply_enabled") is True and mode != "automatic":
            return JSONResponse(
                {"success": False, "message": "Automatic replies require Automatic Sending mode."},
                status_code=409,
            )
        if body.get("auto_reply_enabled") is True and config.channels.email.provider == "instantly":
            return JSONResponse(
                {"success": False,
                 "message": "Claude auto-reply requires a native mailbox with the local Outbox gates."},
                status_code=409,
            )
    state = _state()
    await state.init_db()
    try:
        return {"success": True, "controls": await update_controls(state, body)}
    except ValueError as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=400)


@app.get("/api/knowledge")
async def list_knowledge_api():
    from sellbird.knowledge_ingest import knowledge_source_is_current
    from sellbird.workspace_home import current_home

    state = _state()
    await state.init_db()
    entries = await state.list_knowledge_entries()
    history = await state.list_knowledge_review_history()
    history_by_entry: dict[str, list[dict]] = {}
    for event in history:
        history_by_entry.setdefault(event["entry_id"], []).append(event)
    for entry in entries:
        entry["source_current"] = knowledge_source_is_current(entry, current_home().root)
        entry["content_sha256"] = hashlib.sha256(
            entry["content"].encode("utf-8")
        ).hexdigest()
        entry["review_history"] = history_by_entry.get(entry["id"], [])
    return {"entries": entries}


@app.get("/api/knowledge/import-preview")
async def preview_knowledge_import_api():
    from sellbird.knowledge_ingest import preview_knowledge_sources
    from sellbird.workspace_home import current_home

    try:
        return preview_knowledge_sources(current_home().root)
    except (OSError, UnicodeError, ValueError) as exc:
        logger.warning("Knowledge source preview failed (%s)", type(exc).__name__)
        return JSONResponse(
            {"success": False, "message": "The local knowledge source could not be previewed."},
            status_code=409,
        )


@app.post("/api/knowledge/import")
async def stage_knowledge_import_api(request: Request):
    from sellbird.knowledge_ingest import stage_knowledge_candidates
    from sellbird.workspace_home import current_home

    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or set(body) != {"candidate_ids"}:
        return JSONResponse(
            {"success": False, "message": "candidate_ids must be provided"},
            status_code=400,
        )
    state = _state()
    await state.init_db()
    try:
        result = await stage_knowledge_candidates(
            state, body["candidate_ids"], current_home().root,
        )
        await state.log_action(
            "knowledge_candidates_staged", "dashboard",
            {"staged": result["staged"], "already_present": result["already_present"]},
        )
        return {"success": True, **result}
    except (ValueError, OSError, UnicodeError) as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=400)


@app.post("/api/knowledge")
async def save_knowledge_api(request: Request):
    state = _state()
    await state.init_db()
    try:
        body = await request.json()
    except ValueError:
        body = None
    if (not isinstance(body, dict)
            or set(body) - {"id", "title", "category", "content", "source_ref"}
            or not all(isinstance(body.get(k), str)
                       for k in ("title", "category", "content", "source_ref"))):
        return JSONResponse({"success": False,
                             "message": "title, category, content, and source_ref are required"},
                            status_code=400)
    from sellbird.operator_center import redact_secrets

    content = body["content"]
    if redact_secrets(content) != content:
        return JSONResponse(
            {"success": False, "message": "Remove credentials before saving knowledge."},
            status_code=400,
        )
    if not body["source_ref"].strip() or len(body["source_ref"]) > 1000:
        return JSONResponse(
            {"success": False, "message": "A source reference of 1-1000 characters is required."},
            status_code=400,
        )
    try:
        source = {}
        entry_id_raw = str(body.get("id") or "")
        if entry_id_raw:
            rows = await query_db(
                """SELECT source_ref, source_path, source_section, source_sha256, ingested_at
                   FROM knowledge_entries WHERE id=?""",
                (entry_id_raw,),
            )
            if rows and rows[0]["source_ref"] == body["source_ref"]:
                source = {key: rows[0][key] for key in (
                    "source_ref", "source_path", "source_section", "source_sha256", "ingested_at",
                )}
        source.setdefault("source_ref", body["source_ref"])
        entry_id = await state.save_knowledge_entry(
            entry_id_raw, body["title"], body["category"], body["content"],
            **source,
        )
        await state.log_action("knowledge_saved", "dashboard",
                               {"entry_id": entry_id, "approved": False})
        return {"success": True, "id": entry_id, "approved": False}
    except ValueError as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=400)


async def _review_knowledge_api(
    entry_id: str, request: Request, forced_decision: str | None = None,
):
    try:
        body = await request.json()
    except ValueError:
        body = None
    expected = {"reviewed_by", "verified", "note"}
    if forced_decision is None:
        expected.add("decision")
    if (not isinstance(body, dict) or set(body) != expected
            or not isinstance(body.get("reviewed_by"), str)
            or not isinstance(body.get("verified"), bool)
            or not isinstance(body.get("note"), str)
            or (forced_decision is None and not isinstance(body.get("decision"), str))):
        return JSONResponse(
            {"success": False, "message": "A reviewer, decision, verification, and note are required."},
            status_code=400,
        )
    decision = forced_decision or body["decision"]
    decisions = {
        "approve": "approved",
        "reject": "rejected",
        "needs_revision": "needs_revision",
        "keep_pending": "pending",
    }
    if decision not in decisions:
        return JSONResponse(
            {"success": False, "message": "Unknown knowledge review decision."},
            status_code=400,
        )
    if not body["reviewed_by"].strip() or len(body["reviewed_by"].strip()) > 200:
        return JSONResponse(
            {"success": False, "message": "Reviewer name must be between 1 and 200 characters."},
            status_code=400,
        )
    if len(body["note"]) > 2000:
        return JSONResponse(
            {"success": False, "message": "Review note must be at most 2000 characters."},
            status_code=400,
        )
    if (decisions[decision] == "approved") != body["verified"]:
        return JSONResponse(
            {"success": False, "message": "Approval requires explicit verification; other decisions must not verify."},
            status_code=400,
        )

    state = _state()
    await state.init_db()
    entries = await state.list_knowledge_entries()
    entry = next((item for item in entries if item["id"] == entry_id), None)
    if entry is None:
        return JSONResponse({"success": False, "message": "entry not found"}, status_code=404)
    from sellbird.knowledge_ingest import knowledge_source_is_current
    from sellbird.workspace_home import current_home

    source_root = current_home().root
    entry["source_current"] = knowledge_source_is_current(entry, source_root)
    entry["content_sha256"] = hashlib.sha256(
        entry["content"].encode("utf-8")
    ).hexdigest()
    if decisions[decision] == "approved" and not entry["source_current"]:
        return JSONResponse(
            {"success": False, "message": "The source is missing, untraceable, or has changed."},
            status_code=409,
        )
    if not await state.review_knowledge_entry(
        entry_id,
        decisions[decision],
        verification_status="operator_verified" if decision == "approve" else "unverified",
        reviewed_by=body["reviewed_by"],
        note=body["note"],
        source_root=source_root if decision == "approve" else None,
    ):
        return JSONResponse(
            {"success": False, "message": "The knowledge entry changed or could not be reviewed."},
            status_code=409,
        )
    action = {
        "approve": "knowledge_approved",
        "reject": "knowledge_rejected",
        "needs_revision": "knowledge_revision_requested",
        "keep_pending": "knowledge_kept_pending",
    }[decision]
    await state.log_action(action, "dashboard", {
        "entry_id": entry_id,
        "reviewer": body["reviewed_by"].strip(),
        "decision": decision,
        "content_sha256": entry["content_sha256"],
        "source_sha256": entry["source_sha256"],
        "note": body["note"].strip(),
    })
    return {"success": True}


@app.post("/api/knowledge/{entry_id}/review")
async def review_knowledge_api(entry_id: str, request: Request):
    return await _review_knowledge_api(entry_id, request)


@app.post("/api/knowledge/{entry_id}/approve")
async def approve_knowledge_api(entry_id: str, request: Request):
    return await _review_knowledge_api(entry_id, request, "approve")


@app.post("/api/knowledge/{entry_id}/reject")
async def reject_knowledge_api(entry_id: str, request: Request):
    return await _review_knowledge_api(entry_id, request, "reject")


@app.delete("/api/knowledge/{entry_id}")
async def delete_knowledge_api(entry_id: str):
    state = _state()
    await state.init_db()
    deleted = await state.delete_knowledge_entry(entry_id)
    if deleted:
        await state.log_action("knowledge_deleted", "dashboard", {"entry_id": entry_id})
    return {"success": deleted}


@app.get("/api/trend")
async def get_trend(days: int = 14, tz: int = 0):
    """Daily counts for the last `days` days in the viewer's time zone
    (`tz`: minutes east of UTC; stored times are UTC): contacts found,
    emails sent, first replies. Days with nothing are 0."""
    from datetime import datetime, timedelta
    days = max(1, min(90, days))
    tz = max(-840, min(840, tz))
    shift = f"{tz:+d} minutes"
    today = (datetime.now(UTC) + timedelta(minutes=tz)).date()
    labels = [(today - timedelta(days=n)).isoformat() for n in range(days - 1, -1, -1)]

    async def per_day(table: str, column: str, where: str = "") -> list[int]:
        rows = await query_db(
            f"SELECT date({column}, ?) AS d, COUNT(*) AS n FROM {table} "
            f"WHERE date({column}, ?) >= ? {where} GROUP BY d", (shift, shift, labels[0]))
        counts = {r["d"]: r["n"] for r in rows}
        return [counts.get(day, 0) for day in labels]

    return {
        "days": labels,
        "found": await per_day("prospects", "created_at"),
        "sent": await per_day("outbox", "sent_at", "AND status = 'sent'"),
        "replies": await per_day("conversations", "created_at"),
    }


@app.get("/api/activity")
async def get_activity():
    rows = await query_db("SELECT * FROM actions ORDER BY created_at DESC LIMIT 100")
    for row in rows:
        try:
            row["details"] = json.loads(row.get("details_json", "{}"))
        except (json.JSONDecodeError, TypeError):
            row["details"] = {}
    return rows


# ── Dashboard UI ──


# ── Discovery: the provider menu, an estimate, and a run ──
#
# This is the only stage that spends money, so the UI never starts one without
# showing what it will cost first.

_discovery_task: asyncio.Task | None = None
_discovery_report: dict | None = None
_discovery_kind = "discover"   # or "profile": reading sites has no stop switch


def _discovery_queries(body: dict, config):
    from sellbird.collectors.discover import build_queries, preset_problem

    preset = str(body.get("preset") or "")
    problem = preset_problem(preset, str(body.get("provider") or ""), config=config)
    if problem:
        raise ValueError(problem)
    cities = [c.strip() for c in (body.get("cities") or []) if c.strip()] or None
    return build_queries(
        config, cities=cities,
        depth=int(body.get("depth") or 30),
        limit=int(body.get("limit") or 100),
        preset=preset,
    )


@app.get("/api/discover/providers")
async def get_discovery_providers():
    """What each source does, what it costs, and whether it's ready to use."""
    try:
        from sellbird.collectors.discover import DEFAULT_PROVIDER, provider_menu
        from sellbird.config import load_env

        state = _state()
        await state.init_db()
        return {
            "providers": provider_menu(load_env().model_dump()),
            "default": DEFAULT_PROVIDER,
            "selected": await state.get_setting("discovery_provider") or DEFAULT_PROVIDER,
            "paused": await state.get_setting("discovery_paused"),
            "running": bool(_discovery_task and not _discovery_task.done()),
            "running_kind": _discovery_kind,
            "unprofiled": await state.count_companies_needing_profile(),
            "last_report": _discovery_report,
        }
    except (ValueError, TypeError, OSError) as e:
        logger.exception("discovery providers failed")
        return {"providers": [], "error": str(e)}


@app.post("/api/discover/estimate")
async def estimate_discovery(request: Request):
    """Projected spend and the exact query list, before anything is called."""
    try:
        from sellbird.collectors.discover import PROVIDERS, estimate_cost
        from sellbird.config import load_config

        body = await request.json()
        provider = body.get("provider") or ""
        if provider not in PROVIDERS:
            return JSONResponse({"error": f"unknown provider {provider!r}"},
                                status_code=400)

        try:
            queries = _discovery_queries(body, load_config())
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        return {
            "provider": provider,
            "queries": [q.keyword() for q in queries],
            "query_count": len(queries),
            "estimated_cost": round(estimate_cost(provider, queries), 4),
            "free": PROVIDERS[provider].estimate(queries) == 0,
        }
    except (ValueError, TypeError, OSError) as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/discover/run")
async def start_discovery(request: Request):
    """Kick off a run in the background and hand back immediately.

    Discovery takes minutes, not milliseconds — holding the request open
    would just time out. Progress shows up in the run log.
    """
    global _discovery_task, _discovery_report

    if _discovery_task and not _discovery_task.done():
        return JSONResponse({"success": False, "message": "a run is already going"},
                            status_code=409)
    try:
        from sellbird.collectors.discover import PROVIDERS
        from sellbird.config import load_config
        from sellbird.pipeline import run_prospecting

        body = await request.json()
        provider = body.get("provider") or ""
        if provider not in PROVIDERS:
            return JSONResponse({"success": False,
                                 "message": f"unknown provider {provider!r}"},
                                status_code=400)

        config = load_config()
        try:
            queries = _discovery_queries(body, config)
        except ValueError as e:
            return JSONResponse({"success": False, "message": str(e)}, status_code=400)
        max_spend = float(body.get("max_spend") or 1.0)

        state = _state()
        await state.init_db()
        await state.set_setting("discovery_provider", provider)
        await state.set_setting("discovery_paused", "")

        global _discovery_kind
        _discovery_kind = "discover"

        async def _go():
            global _discovery_report
            try:
                # Discovery chains straight into profiling: reading the sites
                # is free, and it is what makes the results worth anything.
                result = await run_prospecting(state, config, provider, queries,
                                               max_spend=max_spend)
                _discovery_report = {
                    **(result.discover or {}),
                    "profiled_companies": result.profiled_companies,
                    "profile_observations": result.profile_observations,
                    "errors": result.errors,
                    "profile_outcomes": result.profile_outcomes,
                }
            except Exception as exc:
                logger.exception("discovery run failed")
                _discovery_report = {"errors": [str(exc)], "stopped": "failed"}

        _discovery_report = None
        _discovery_task = asyncio.create_task(_go())
        return {"success": True, "queries": len(queries)}
    except (ValueError, TypeError, OSError) as e:
        return JSONResponse({"success": False, "message": str(e)}, status_code=500)


@app.post("/api/profile/run")
async def start_profile():
    """Read the websites of everything discovered but not yet looked at.

    Free and model-free, so there is nothing to estimate and no cap to set.
    """
    global _discovery_task, _discovery_report

    if _discovery_task and not _discovery_task.done():
        return JSONResponse({"success": False, "message": "a run is already going"},
                            status_code=409)
    try:
        from sellbird.pipeline import run_profile_stage

        state = _state()
        await state.init_db()
        pending = await state.count_companies_needing_profile()
        if not pending:
            return {"success": True, "pending": 0}

        async def _go():
            global _discovery_report
            try:
                try:
                    from sellbird.config import ConfigFileNotFoundError, load_config
                    config = load_config()
                except ConfigFileNotFoundError:
                    logger.warning("No configuration file; profiling without ICP context")
                    config = None
                companies, observations, run_id = await run_profile_stage(
                    state, limit=200, config=config)
                _discovery_report = {
                    "profiled_companies": companies,
                    "profile_observations": observations,
                    "profile_outcomes": await state.get_run(run_id) if run_id else {},
                }
            except Exception as exc:
                logger.exception("profile run failed")
                _discovery_report = {"errors": [str(exc)], "stopped": "failed"}

        global _discovery_kind
        _discovery_kind = "profile"
        _discovery_report = None
        _discovery_task = asyncio.create_task(_go())
        return {"success": True, "pending": pending}
    except (ValueError, TypeError, OSError) as e:
        return JSONResponse({"success": False, "message": str(e)}, status_code=500)


@app.post("/api/discover/stop")
async def stop_discovery():
    """Kill switch. Read between batches, so an in-flight run stops cleanly."""
    try:
        state = _state()
        await state.init_db()
        await state.set_setting("discovery_paused", "stopped from dashboard")
        return {"success": True}
    except (ValueError, TypeError, OSError) as e:
        return JSONResponse({"success": False, "message": str(e)}, status_code=500)


def _parse_ts(value) -> datetime | None:
    """SQLite CURRENT_TIMESTAMP / isoformat strings -> naive UTC datetime."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "").split("+")[0])
    except ValueError:
        return None


async def _scalar(sql: str, params: tuple = ()) -> int:
    rows = await query_db(sql, params)
    return int(next(iter(rows[0].values())) or 0) if rows else 0


async def _first(sql: str, params: tuple = (), key: str = "t"):
    """First row's `key`, or None — query_db returns [] on any DB problem."""
    rows = await query_db(sql, params)
    return rows[0].get(key) if rows else None


# A run row still says 'running' after its process was killed (closed window,
# reboot). No new facts for this long means it is not coming back.
STALE_RUN_SECONDS = 900
# Contact-finding has no run row; a recent prospects_checked_at means it is active.
CONTACT_ACTIVE_SECONDS = 180
# Moved on from "waiting to be emailed" (opted_out too: never offered again).
SENT_STATUSES = ("contacted", "replied", "meeting", "closed", "lost", "opted_out")
REPLY_STATUSES = ("replied", "meeting", "closed")


def _eta_text(minutes) -> str:
    if minutes is None:
        return ""
    return "less than a minute left" if minutes < 1 else f"about {round(minutes)} min left"


@app.get("/api/live-status")
async def get_live_status():
    """Plain-language progress: each pipeline step, what is running, how long is left.

    Built for someone who would otherwise keep asking "what's the status?".
    Everything is derived from the database, so it is true whatever started
    the work — `sellbird run`, a CLI command, or a one-off script. Every total
    counts only what the step can act on (a business with no website is never
    read), so a finished step always reaches 100% instead of sticking.
    """
    now = datetime.now(UTC).replace(tzinfo=None)  # DB stores naive UTC
    has_site = "COALESCE(domain, '') != ''"
    companies = await _scalar("SELECT COUNT(*) FROM companies")
    with_site = await _scalar(f"SELECT COUNT(*) FROM companies WHERE {has_site}")
    no_site = companies - with_site
    profiled = await _scalar(
        f"SELECT COUNT(*) FROM companies WHERE {has_site} AND profile_checked_at IS NOT NULL")
    checked = await _scalar(
        f"SELECT COUNT(*) FROM companies WHERE {has_site} "
        "AND profile_checked_at IS NOT NULL AND prospects_checked_at IS NOT NULL")

    prospects = await query_db("SELECT id, email, email_status, status FROM prospects")
    with_email = [p for p in prospects if p.get("email")]
    by_status: dict[str, int] = {}
    for p in with_email:
        k = (p.get("email_status") or "guess").lower()
        by_status[k] = by_status.get(k, 0) + 1
    deliverable = {p["id"] for p in with_email
                   if (p.get("email_status") or "") in ("verified", "risky")}
    unconfirmed = sum(n for k, n in by_status.items()
                      if k not in ("verified", "risky", "invalid"))

    # Drafts are counted per person, not per campaign: one campaign can cover many.
    drafted: set[str] = set()
    for row in await query_db("SELECT prospect_ids_json FROM campaigns"):
        try:
            ids = json.loads(row.get("prospect_ids_json") or "[]")
        except (json.JSONDecodeError, TypeError):
            ids = []
        if isinstance(ids, list):
            drafted.update(i for i in ids if isinstance(i, str))
    sent = {p["id"] for p in prospects if p.get("status") in SENT_STATUSES}
    # Who is left for the user to send by hand: only when Sellbird can't send
    # itself, and never someone Sellbird has queued, sent to, or can't reach.
    sellbird_sends = await _sellbird_can_send()
    awaiting_review = await _scalar("SELECT COUNT(*) FROM outbox WHERE status = 'pending_review'")
    by_hand: set[str] = set()
    if not sellbird_sends:
        skip = await _sellbird_committed_ids() | await _hand_sent_ids()
        by_hand = {p["id"] for p in prospects
                   if p["id"] in drafted and p["id"] not in skip
                   and (p.get("status") or "new") in HAND_SENDABLE_STATUSES
                   and (p.get("email_status") or "guess") in HAND_SENDABLE_EMAIL}
    replies = sum(1 for p in prospects if p.get("status") in REPLY_STATUSES)
    cost = float(await _first(
        "SELECT COALESCE(SUM(cost_usd), 0) AS c FROM runs", key="c") or 0)

    running, stopped = [], []
    for run in await query_db(
            "SELECT * FROM runs WHERE status = 'running' ORDER BY started_at"):
        started = _parse_ts(run.get("started_at"))
        elapsed = max(0.0, (now - started).total_seconds()) if started else 0.0
        last = _parse_ts(run.get("heartbeat_at")) or _parse_ts(await _first(
            "SELECT MAX(observed_at) AS t FROM observations WHERE run_id = ?",
            (run["id"],))) or started
        item = {"stage": run.get("stage"), "provider": run.get("provider"),
                "elapsed_min": round(elapsed / 60, 1), "eta_min": None}
        if last and (now - last).total_seconds() > STALE_RUN_SECONDS:
            stopped.append(item)
            continue
        if run.get("stage") == "profile" and started:
            done_in_run = await _scalar(
                f"SELECT COUNT(*) FROM companies WHERE {has_site} AND profile_checked_at >= ?",
                (run["started_at"],))
            left = max(0, with_site - profiled)
            if left and done_in_run and elapsed > 0:
                item["eta_min"] = left / (done_in_run / elapsed) / 60
        running.append(item)

    last_contact = _parse_ts(await _first(
        "SELECT MAX(prospects_checked_at) AS t FROM companies"))
    finding_emails = bool(
        last_contact and (now - last_contact).total_seconds() < CONTACT_ACTIVE_SECONDS)
    reading = any(r["stage"] == "profile" for r in running)
    finding = any(r["stage"] == "discover" for r in running)

    def step(label, done, total, active, detail, info=False):
        if active:
            state_ = "running"
        elif info:
            state_ = "done" if done else "waiting"
        elif total and done >= total:
            state_ = "done"
        elif done:
            state_ = "partial"
        else:
            state_ = "waiting"
        return {"label": label, "done": done, "total": total,
                "state": state_, "detail": detail}

    profile_eta = next((r["eta_min"] for r in running if r["stage"] == "profile"), None)
    read_detail = f"{profiled} of {with_site} read"
    if reading and profile_eta is not None:
        read_detail += " · " + _eta_text(profile_eta)
    if no_site:
        read_detail += f" · {no_site} have no website (skipped)"

    steps = [
        step("Find businesses", companies, 0, finding,
             f"{companies} businesses found", info=True),
        step("Read their websites", profiled, with_site, reading, read_detail),
        step("Find emails", checked, profiled, finding_emails,
             f"{checked} of {profiled} checked · {len(with_email)} emails found"),
        step("Check emails are real", len(with_email) - unconfirmed, len(with_email), False,
             f"{by_status.get('verified', 0)} verified · {by_status.get('risky', 0)} risky · "
             f"{unconfirmed} not confirmed"
             + (f" · {by_status['invalid']} bad" if by_status.get("invalid") else "")),
        step("Write first emails", len(drafted), len(deliverable | drafted), False,
             f"{len(drafted)} written · see Campaigns"),
        step("Sent", len(sent & drafted), len(drafted), False,
             f"{len(sent & drafted)} of {len(drafted)} sent"),
        step("Replies", replies, 0, False,
             f"{replies} replies" if replies else "No replies yet", info=True),
    ]

    next_tab = ""   # where the next step is done, when it's done in the dashboard
    plan = None
    if reading or finding:
        next_up = "Wait — Sellbird is working. This page updates by itself."
    elif finding_emails:
        next_up = "Wait — emails are being found."
    elif stopped:
        next_up, next_tab = "A job stopped before finishing. Run it again.", "discover"
    elif sellbird_sends and awaiting_review:
        next_up, next_tab = f"Review the {awaiting_review} draft(s) waiting in the Outbox.", "outbox"
    elif by_hand:
        next_up, next_tab = f"Open Campaigns and send the {len(by_hand)} unsent email(s).", "campaigns"
    else:
        # The Next stage comes from the authoritative backend planner, never
        # from independently inferred counters.
        plan = await _acquisition_plan()
        if plan.get("error"):
            next_up = f"Acquisition plan unavailable: {plan['error']}"
            next_tab = ""
        elif plan.get("blockers"):
            next_up = plan["blockers"][0]
            next_tab = "controls"
        elif plan["next_stage"] == "discover":
            if plan["eligible_count"] > 0:
                next_up = (f"Find businesses to grow your list ({plan['eligible_count']} "
                           f"search{'es' if plan['eligible_count'] != 1 else ''} available).")
            else:
                next_up = "Search for businesses to get started."
            next_tab = "discover"
        elif not plan.get("can_start"):
            label = plan.get("next_stage_label") or "acquisition"
            next_up = f"No acquisition work is ready right now ({label})."
            next_tab = ""
        else:
            next_up = (f"{plan['next_stage_label']} for {plan['eligible_count']} "
                       f"business{'es' if plan['eligible_count'] != 1 else ''}.")
            next_tab = "controls"

    return {
        "steps": steps,
        "running": [dict(r, eta_text=_eta_text(r["eta_min"])) for r in running],
        "stopped": stopped,
        "next": next_up,
        "next_tab": next_tab,
        "plan": plan,
        "cost_usd": round(cost, 4),
        "updated_at": now.isoformat() + "Z",
    }


def _require_approval_now() -> bool:
    try:
        from sellbird.config import load_config
        return bool(load_config(str(_resolve_config_file())).channels.email.require_approval)
    except ValueError:
        return True


@app.get("/api/today")
async def get_today():
    """What needs a human, right now.

    The dashboard opens here rather than on a setup checklist: the question a
    returning user actually has is "is anything waiting on me?", and the
    answer is usually a short list or nothing at all.
    """
    items: list[dict] = []
    stats: dict = {}
    try:
        from sellbird.signals import seed_signal_catalog

        state = _state()
        await state.init_db()
        await seed_signal_catalog(state)

        codes = await state.get_signal_codes()
        proposed = [c for c in codes if c.get("status") == "proposed"]
        confirmed = [c for c in codes if c.get("status") == "confirmed"]
        pending = await state.get_outbox(status="pending_review", limit=200)
        approved = await state.get_outbox(status="approved", limit=200)
        paused = await state.get_setting("sending_paused")
        counts = await state.count_prospects_by_status()

        convos = await query_db(
            "SELECT COUNT(*) AS n FROM conversations WHERE status = 'open'"
        )
        open_convos = convos[0]["n"] if convos else 0
        handed = await query_db(
            "SELECT COUNT(*) AS n FROM conversations WHERE status = 'needs_human'"
        )
        needs_human = handed[0]["n"] if handed else 0
        companies = await query_db("SELECT COUNT(*) AS n FROM companies")
        n_companies = companies[0]["n"] if companies else 0

        unprofiled_count = await state.count_companies_needing_profile()
        stats = {
            "companies": n_companies,
            "prospects": sum(counts.values()),
            "signals_confirmed": len(confirmed),
            "outbox_pending": len(pending),
            "outbox_approved": len(approved),
            "open_conversations": open_convos,
            "needs_human": needs_human,
            "signals_proposed": len(proposed),
            "email_provider": _current_provider(),
            "unprofiled": unprofiled_count,
        }
        # Ordered by how much it blocks Sellbird from doing anything at all.
        brain = await _brain_status()
        if brain.get("status") == "paused":
            who = "Codex" if brain.get("provider") == "codex" else "Sellbird's model"
            items.append({
                "key": "brain-paused", "tone": "bad",
                "title": f"{who} is paused, so Sellbird is waiting",
                "detail": (str(brain.get("reason") or "It can't be used right now.")[:300] +
                           " Replies and queued emails are untouched; Sellbird resumes "
                           "once it's fixed. sellbird status --check says what's wrong."),
                "action": "Open the log", "tab": "controls",
            })

        from sellbird.agents.writer import EMAIL_RULES_PROBLEM_KEY
        rules_problem = await state.get_setting(EMAIL_RULES_PROBLEM_KEY)
        if rules_problem:
            items.append({
                "key": "email-rules", "tone": "bad",
                "title": "Sellbird isn't writing emails: your email rules can't be used",
                "detail": (f"{rules_problem}. Fix the file, or clear writer.email_rules "
                           "to use Sellbird's built-in rules."),
                "action": "Open the log", "tab": "controls",
            })

        hold = await state.current_sends_held()
        if hold:
            from sellbird.sending_mode import held_message
            title, detail = held_message(hold, waiting=len(approved))
            items.append({
                "key": "sends-held", "tone": "bad", "title": title, "detail": detail,
                "action": "Open the log", "tab": "controls",
            })

        if paused:
            items.append({
                "key": "paused", "tone": "bad",
                "title": "Sending is paused",
                "detail": str(paused) + ". Nothing will go out until you resume it.",
                "action": "Review and resume", "tab": "outbox",
            })

        # Cold email waiting on the optional Precleared check: its free
        # checks ran out, the key was rejected, or it couldn't be reached.
        from sellbird.integrations.precleared import current_hold, hold_message
        try:
            from sellbird.config import load_config
            loaded = load_config(str(_resolve_config_file()))
        except ValueError:
            loaded = None  # can't judge: show the hold rather than hide it
        precleared_hold = await current_hold(state, loaded)
        if precleared_hold:
            message = hold_message(precleared_hold)
            items.append({
                "key": "precleared-hold", "tone": message["tone"],
                "title": message["title"], "detail": message["detail"],
                "action": "Open the log", "tab": "controls",
                "url": message["url"], "url_label": message["url_label"],
            })

        setup = await get_setup_status()
        if isinstance(setup, dict) and setup.get("percent", 100) < 100:
            missing = [c["label"] for c in setup.get("checks", [])
                       if c.get("required") and not c.get("done")]
            items.append({
                "key": "setup", "tone": "warn",
                "title": "Finish setting Sellbird up",
                "detail": ", ".join(missing[:3]) or "Some required steps are incomplete.",
                "action": "Open setup", "tab": "settings",
            })

        if proposed:
            items.append({
                "key": "signals", "tone": "warn",
                "title": (f"{len(proposed)} signal waiting for your confirmation"
                          if len(proposed) == 1
                          else f"{len(proposed)} signals waiting for your confirmation"),
                "detail": ("Sellbird won't collect anything you haven't approved. "
                           "Confirm which signals define a good prospect for you."),
                "action": "Review signals", "tab": "signals",
            })
        elif not confirmed:
            items.append({
                "key": "signals-none", "tone": "warn",
                "title": "No signals confirmed",
                "detail": "Every signal is rejected, so prospecting has nothing to collect.",
                "action": "Review signals", "tab": "signals",
            })

        if not n_companies and confirmed:
            items.append({
                "key": "discover", "tone": "good",
                "title": "No companies yet",
                "detail": ("Signals are confirmed but nothing has been collected. "
                           "Discovery is free to try — no account needed."),
                "action": "Find businesses", "tab": "discover",
            })

        unprofiled = unprofiled_count
        if unprofiled:
            items.append({
                "key": "profile", "tone": "good",
                "title": f"{unprofiled} companies not looked at yet",
                "detail": ("Reading their websites is free and it is what makes "
                           "an email specific — who their agency is, what they "
                           "are missing, whether they are spending on ads."),
                "action": "Read their sites", "tab": "discover",
            })

        if needs_human:
            items.append({
                "key": "needs-human", "tone": "bad",
                "title": (f"{needs_human} conversation needs you" if needs_human == 1
                          else f"{needs_human} conversations need you"),
                "detail": ("Sellbird stopped and handed these over: an escalation, or a "
                           "reply it had no safe answer for. Reply yourself, then close "
                           "it or hand it back."),
                "action": "Read them", "tab": "conversations",
            })

        if pending:
            items.append({
                "key": "outbox", "tone": "warn",
                "title": (f"{len(pending)} email waiting for approval" if len(pending) == 1
                          else f"{len(pending)} emails waiting for approval"),
                "detail": ("Nothing sends until you approve it. Read them one at a time."
                           if _require_approval_now() else
                           "Autopilot sends the rest on its own; these wait for you. "
                           "Read them one at a time."),
                "action": "Open the decisions desk", "tab": "outbox",
            })

        if open_convos:
            items.append({
                "key": "replies", "tone": "good",
                "title": (f"{open_convos} live conversation" if open_convos == 1
                          else f"{open_convos} live conversations"),
                "detail": "People replied. Check how Sellbird is handling them.",
                "action": "Read conversations", "tab": "conversations",
            })

        return {"items": items, "stats": stats}
    except (ValueError, TypeError, OSError) as e:
        logger.exception("today load failed")
        return {"items": [], "stats": stats, "error": str(e)}


# ── Signals: Sellbird proposes, the user confirms ──
#
# Nothing is collected until a human has said yes to it. This is the gate the
# whole prospecting pipeline hangs off: collectors ask `state.confirmed_signal_codes()`
# and skip anything that isn't in the set.

CATEGORY_META = {
    "discovery": {
        "label": "Discovery — who exists",
        "blurb": "How Sellbird finds businesses at all, and how visible they are. "
                 "This is the only stage that costs money.",
    },
    "profile": {
        "label": "Profile — what they are",
        "blurb": "Read from the pages a business already publishes. Free, no AI "
                 "tokens, three HTTP requests per company. These are the signals "
                 "that make an email specific.",
    },
    "people": {
        "label": "People — who decides",
        "blurb": "Named humans and whether they're the one who can say yes.",
    },
    "verification": {
        "label": "Contactability — can you reach them",
        "blurb": "Whether the address will actually deliver, and what to do when "
                 "it won't.",
    },
}
CATEGORY_ORDER = ["discovery", "profile", "people", "verification"]


@app.get("/api/signals")
async def get_signals():
    """The signal vocabulary, grouped for review, with live cohort sizes."""
    try:
        from sellbird.signals import seed_signal_catalog

        state = _state()
        await state.init_db()
        # Seeding is idempotent and never overrides a decision the user made,
        # so it is safe to run on every load — new signals shipped in an
        # upgrade show up as `proposed` without any migration step.
        await seed_signal_catalog(state)

        codes = await state.get_signal_codes()
        counts = {c["signal_code"]: c for c in await state.signal_counts()}

        groups, summary = [], {"proposed": 0, "confirmed": 0, "rejected": 0}
        for cat in CATEGORY_ORDER:
            rows = []
            for sig in codes:
                if sig.get("category") != cat:
                    continue
                seen = counts.get(sig["code"], {})
                rows.append({
                    **sig,
                    "companies": seen.get("companies", 0),
                    "observations": seen.get("observations", 0),
                })
            if rows:
                meta = CATEGORY_META.get(cat, {})
                groups.append({
                    "key": cat,
                    "label": meta.get("label", cat.title()),
                    "blurb": meta.get("blurb", ""),
                    "signals": rows,
                })
        for sig in codes:
            summary[sig.get("status", "proposed")] = (
                summary.get(sig.get("status", "proposed"), 0) + 1
            )

        return {"summary": summary, "groups": groups, "total": len(codes)}
    except (ValueError, TypeError, OSError) as e:
        logger.exception("signals load failed")
        return {"error": str(e), "groups": [], "summary": {}}


@app.post("/api/signals/status")
async def set_signals_status(request: Request):
    """Confirm or reject one signal, or a whole category at once."""
    try:
        body = await request.json()
        status = (body.get("status") or "").strip()
        codes = body.get("codes") or ([body["code"]] if body.get("code") else [])
        if status not in ("proposed", "confirmed", "rejected"):
            return JSONResponse(
                {"success": False, "message": f"invalid status: {status!r}"},
                status_code=400,
            )
        if not codes:
            return JSONResponse(
                {"success": False, "message": "no signal codes given"}, status_code=400
            )

        from sellbird.signals import seed_signal_catalog

        state = _state()
        await state.init_db()
        # Seed first: a confirm that arrives before anything has loaded the
        # catalog would otherwise report success while changing nothing.
        await seed_signal_catalog(state)

        changed, unknown = 0, []
        for code in codes:
            if await state.set_signal_status(code, status):
                changed += 1
            else:
                unknown.append(code)
        return {
            "success": True, "changed": changed,
            "status": status, "unknown": unknown,
        }
    except (ValueError, TypeError, OSError) as e:
        return JSONResponse({"success": False, "message": str(e)}, status_code=500)


COHORT_PAGE_SIZE = 50
COHORT_MAX_PAGE_SIZE = 200


async def _cohort_companies(require: list[str], exclude: list[str],
                            offset: int = 0, limit: int | None = None,
                            ranges: list[dict] | None = None):
    state = _state()
    await state.init_db()
    return await state.cohort_companies(require, exclude, offset, limit,
                                        ranges=ranges)


def _codes(raw) -> list[str]:
    """Accept lists or CSV strings, with bounded SQL parameter counts."""
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, list) or any(not isinstance(c, str) for c in raw):
        raise ValueError("signals must be a list of strings or comma-separated string")
    codes = list(dict.fromkeys(c.strip() for c in raw if c.strip()))
    if len(codes) > 200 or any(len(c) > 128 for c in codes):
        raise ValueError("too many or oversized signal codes")
    return codes


COHORT_MAX_RANGES = 20


def _range_bound(raw):
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise TypeError("range bounds must be numbers")
    value = float(raw)
    if math.isnan(value) or abs(value) > 1e12:
        raise ValueError("range bound is out of bounds")
    return value


def _ranges(raw) -> list[dict]:
    """Numeric cohort filters: a list of {code, min, max}, or the CSV query
    form "SERP_RANK:11:30,MAPS_RANK::3". At least one bound per range."""
    if raw is None or raw == "" or raw == []:
        return []
    if isinstance(raw, str):
        items = []
        for part in raw.split(","):
            if not part.strip():
                continue
            pieces = part.split(":")
            if len(pieces) != 3:
                raise ValueError("ranges look like CODE:min:max")
            items.append({"code": pieces[0], "min": pieces[1], "max": pieces[2]})
        raw = items
    if not isinstance(raw, list) or any(not isinstance(r, dict) for r in raw):
        raise ValueError("ranges must be a list of {code, min, max}")
    if len(raw) > COHORT_MAX_RANGES:
        raise ValueError("too many ranges")
    out = []
    for r in raw:
        code = r.get("code")
        if not isinstance(code, str) or not code.strip() or len(code) > 128:
            raise ValueError("each range needs a signal code")
        low, high = _range_bound(r.get("min")), _range_bound(r.get("max"))
        if low is None and high is None:
            raise ValueError(f"range on {code} needs a min or a max")
        if low is not None and high is not None and low > high:
            raise ValueError(f"range on {code}: min is above max")
        out.append({"code": code.strip(), "min": low, "max": high})
    return out


def _cohort_integer(raw, default):
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise TypeError("offset and limit must be integers")
    value = int(raw)
    if abs(value) > 9223372036854775807:
        raise ValueError("offset or limit is too large")
    return value


@app.post("/api/cohort")
async def preview_cohort(request: Request):
    """How many companies carry ALL these signals and none of those.

    The payoff for confirming signals: a cohort is a query, not a list. Set
    intersection happens in SQL — intersecting in JS over a capped fetch
    silently returns the wrong answer. ``offset``/``limit`` page through the
    matches; ``size`` is always the whole cohort. ``ranges`` adds numeric
    filters — ``[{"code": "SERP_RANK", "min": 11, "max": 30}]``.
    """
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise TypeError("request body must be an object")
        require = _codes(body.get("require"))
        exclude = _codes(body.get("exclude"))
        ranges = _ranges(body.get("ranges"))
        offset = max(0, _cohort_integer(body.get("offset"), 0))
        limit = min(max(1, _cohort_integer(body.get("limit"), COHORT_PAGE_SIZE)),
                    COHORT_MAX_PAGE_SIZE)
        if not require and not ranges:
            return {"size": 0, "offset": 0, "limit": limit, "companies": []}

        size, rows = await _cohort_companies(require, exclude, offset, limit,
                                             ranges=ranges)
        return {"size": size, "offset": offset, "limit": limit,
                "companies": rows}
    except (ValueError, TypeError) as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except (ValueError, TypeError, OSError) as e:
        return JSONResponse({"size": 0, "companies": [], "error": str(e)}, status_code=500)


def _csv_cell(value):
    text = str(value or "")
    # Spreadsheet software may ignore leading whitespace before formulas.
    if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")):
        return "'" + text
    return text


@app.get("/api/cohort.csv")
async def export_cohort(require: str = "", exclude: str = "", ranges: str = ""):
    """The whole cohort as a CSV download — every match, not just one page."""
    import csv
    import io

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["name", "domain", "website", "industry", "location"])
    try:
        codes = _codes(require)
        excluded = _codes(exclude)
        bounds = _ranges(ranges)
        if codes or bounds:
            _, rows = await _cohort_companies(codes, excluded, ranges=bounds)
            for r in rows:
                writer.writerow([_csv_cell(r.get(k)) for k in
                                 ("name", "domain", "website", "industry", "location")])
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except (ValueError, TypeError, OSError) as e:
        logger.warning("Cohort export failed: %s", e)
        return JSONResponse({"error": "Cohort export failed"}, status_code=500)
    return PlainTextResponse(
        buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="cohort.csv"'},
    )


@app.get("/api/runs")
async def get_runs_api():
    """The collector run log — what ran, when, what it produced and cost."""
    try:
        state = _state()
        await state.init_db()
        await state.sweep_stale_runs()
        runs = await state.get_runs(limit=25)
        # Same rule as the live panel: a "running" run that has recorded
        # nothing for STALE_RUN_SECONDS has stopped, whatever its row says.
        now = datetime.now(UTC).replace(tzinfo=None)
        for run in runs:
            if run.get("status") != "running":
                continue
            last = _parse_ts(run.get("heartbeat_at")) or _parse_ts(await _first(
                "SELECT MAX(observed_at) AS t FROM observations WHERE run_id = ?",
                (run["id"],))) or _parse_ts(run.get("started_at"))
            if last and (now - last).total_seconds() > STALE_RUN_SECONDS:
                run["status"] = "stalled"
        return runs
    except (ValueError, TypeError, OSError) as e:
        return {"error": str(e)}


WEB_DIR = (Path(__file__).resolve().parent / "web")


TEXT_TYPES = {".css": "text/css", ".js": "text/javascript", ".svg": "image/svg+xml"}
BINARY_TYPES = {".woff2": "font/woff2", ".woff": "font/woff", ".png": "image/png"}


@app.get("/static/{path:path}")
async def static_file(path: str):
    """Serve the dashboard's own assets from disk.

    Read per-request rather than cached at import: editing app.css and hitting
    reload is the whole point of having them as real files. Fonts are vendored
    rather than fetched from a CDN — this is a local tool and it should work
    with the network off.
    """
    target = (WEB_DIR / path).resolve()
    root = WEB_DIR.resolve()
    if not target.is_file() or not target.is_relative_to(root):
        return PlainTextResponse("not found", status_code=404)

    if target.suffix in BINARY_TYPES:
        return Response(
            target.read_bytes(),
            media_type=BINARY_TYPES[target.suffix],
            headers={"Cache-Control": "public, max-age=604800"},
        )
    return PlainTextResponse(
        target.read_text(encoding="utf-8"),
        media_type=TEXT_TYPES.get(target.suffix, "text/plain"),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/", response_class=HTMLResponse)
async def dashboard():
    return (WEB_DIR / "index.html").read_text(encoding="utf-8")


class DashboardSetupError(Exception):
    """The dashboard can't start safely; the message says what to do."""


def _check_loopback_bind(host: str) -> str:
    """The host to bind, which must be a loopback address. The dashboard has
    no remote-access mode: from another machine, use an SSH tunnel."""
    name = (host or "").strip().lower()
    if name.startswith("[") and name.endswith("]"):
        name = name[1:-1]
    if not auth.is_loopback(name):
        raise DashboardSetupError(
            f"Refusing to listen on {host!r}: the dashboard only listens on this machine "
            "(127.0.0.1, ::1 or localhost). To reach it from elsewhere, tunnel instead: "
            "ssh -L 5555:127.0.0.1:5555 <this-host>")
    return name


def dashboard_url(host: str = "127.0.0.1", port: int = 5555) -> str:
    """The unlock link. The token rides in the #fragment, which browsers
    never send to the server (so it stays out of logs and Referer); the
    page moves it to sessionStorage and strips it from the address bar."""
    name = _check_loopback_bind(host)
    try:
        if ipaddress.ip_address(name).version == 6:
            name = f"[{name}]"
    except ValueError:
        pass
    return f"http://{name}:{port}/#token={token_store.get()}"


# ── Port selection: the dashboard never takes a port that belongs to someone
# else, and it never starts a second R Flow instance on a port that is already
# serving a current backend. ──

def _bind_family(host: str) -> int:
    return socket.AF_INET6 if host == "::1" else socket.AF_INET


def _port_available(host: str, port: int) -> bool:
    """True when nothing is listening on loopback host:port.

    A quick bind+listen is more reliable than a connection probe: a refused
    connection means the port is free, and we never leave a socket behind."""
    try:
        with socket.socket(_bind_family(host), socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((host, port))
            s.listen(1)
        return True
    except OSError:
        return False


def _find_available_port(host: str) -> int:
    """Ask the OS for an unused loopback port, then release it."""
    with socket.socket(_bind_family(host), socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((host, 0))
        s.listen(1)
        return s.getsockname()[1]


def _instance_on_port(host: str, port: int, timeout: float = 1.0) -> dict | None:
    """Query ``http://host:port/api/instance``.

    Only an R Flow backend answers with a JSON body carrying an ``instance`` id.
    Anything else (an unrelated service, a non-JSON response, nothing) is
    treated as "not R Flow" so we never mistake another program for us."""
    url = f"http://{host}:{port}/api/instance"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            if response.status == 200:
                body = json.loads(response.read().decode("utf-8"))
                if isinstance(body, dict) and isinstance(body.get("instance"), str):
                    return body
    except (urllib.error.URLError, urllib.error.HTTPError, OSError,
            ValueError, TimeoutError):
        pass
    return None


def _process_still_alive(pid: int) -> bool:
    """True when the process still exists (signal 0 is a probe, not a kill)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        # We can't signal it (different user, etc.); treat as gone to avoid
        # hanging forever on something we can't act on.
        return False
    return True


def _graceful_shutdown(pid: int, host: str, port: int, wait: float = 10.0) -> bool:
    """Ask an outdated R Flow backend to stop and wait for the port to free.

    Returns True when the port is free and the process exited; False when it
    did not shut down in time (the caller explains the PID and tells the
    operator how to stop it manually). We never SIGKILL: a stale backend owns
    its process, and a forced kill could lose its in-flight state."""
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True  # already gone
    except OSError:
        return False  # can't signal it; don't hang
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if _port_available(host, port) and not _process_still_alive(pid):
            return True
        time.sleep(0.25)
    return False


def _select_port(host: str, port: int) -> int:
    """Choose the port the dashboard will bind to.

    - The requested port is free: use it.
    - An outdated R Flow backend owns it: shut it down gracefully, then use it.
    - A current R Flow backend already owns it: start elsewhere (no duplicate).
    - Anything else owns it: pick an available local port (never steal it).
    """
    if _port_available(host, port):
        return port
    info = _instance_on_port(host, port)
    if info is not None:
        pid = info.get("pid")
        stale = info.get("stale") is True or info.get("code_version") is None
        if pid and stale:
            if _graceful_shutdown(pid, host, port):
                return port
            raise DashboardSetupError(
                f"Port {port} is held by an outdated R Flow backend (PID {pid}) "
                "that did not shut down gracefully. Stop that process — for "
                f"example run `kill {pid}` in the terminal where it is running "
                "(or open Activity Monitor and quit it) — then start R Flow again.")
        return _find_available_port(host)
    return _find_available_port(host)


# Which dashboard answers on this port: a random id per process, never the
# token. The MCP server checks it against data/dashboard.json before it sends
# the agent token anywhere (dashboard_auth lets it through unauthenticated).
INSTANCE_ID = uuid.uuid4().hex
_CODE_DIR = Path(__file__).resolve().parent


def _code_fingerprint() -> str:
    """Identify the Python source on disk (path, size, mtime), not its content.

    Python keeps the modules it imported at startup, so a server started
    before an update keeps running the old code while the browser loads the
    new dashboard files from disk. Comparing this value at import time with
    the value now tells the UI and the desktop app the backend is stale."""
    digest = hashlib.sha256()
    for path in sorted(_CODE_DIR.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        try:
            info = path.stat()
        except OSError:
            continue
        digest.update(f"{path.relative_to(_CODE_DIR)}:{info.st_size}:{info.st_mtime_ns}\n".encode())
    return digest.hexdigest()[:16]


CODE_VERSION = _code_fingerprint()


@app.get("/api/instance")
async def get_instance():
    current = await asyncio.to_thread(_code_fingerprint)
    return {"instance": INSTANCE_ID, "code_version": CODE_VERSION,
            "stale": current != CODE_VERSION, "pid": os.getpid()}


from sellbird.inbox_routes import router as _inbox_router

app.include_router(_inbox_router)


# ── Extensions (sellbird.extensions): their routes, after every built-in one,
# so an extension can add paths but never replace one. ──
from sellbird import extensions as _extensions

for _router in _extensions.registry().routers:
    app.include_router(_router)


def build_app(*, guard: Middleware | None = None, routers: Sequence[APIRouter] = ()) -> FastAPI:
    """A fresh app serving the module-level ``app``'s routes, middleware and
    exception handlers, for a server that runs Sellbird for someone else.

    ``routers`` come first, so they win over a built-in route on the same
    path. The built-in routes are mounted live, not copied: a route added to
    ``app`` later still reaches every built app. ``guard`` takes
    ``auth.DashboardGuard``'s place in the middleware stack (a server's own
    sign-in instead of the dashboard token). Set ``state.home`` on the result
    to run its requests in that home."""
    new = FastAPI(title=app.title, docs_url=None, redoc_url=None, openapi_url=None)
    for router in routers:
        new.include_router(router)
    new.router.routes.append(Mount("", app=app.router))
    new.user_middleware = [guard if guard is not None and m.cls is auth.DashboardGuard else m
                           for m in app.user_middleware]
    new.exception_handlers.update(app.exception_handlers)
    return new


def start_dashboard(
    host: str = "127.0.0.1", port: int = 5555, *, show_unlock_link: bool = True,
):
    """Start the dashboard server (loopback only, token required).

    The port is resolved by ``_select_port``: if 5555 is held by an unrelated
    service we pick an available local port instead of stealing it; if an
    outdated R Flow backend holds it we shut that backend down gracefully and
    use 5555. The actual bound port is published to data/dashboard.json.
    Production callers suppress the unlock link so it cannot enter service logs.
    """
    import uvicorn

    try:
        bind = _check_loopback_bind(host)
        port = _select_port(bind, port)
        url = dashboard_url(bind, port)
    except (DashboardSetupError, auth.TokenError) as e:
        raise DashboardSetupError(str(e)) from e

    if show_unlock_link:
        print(
            f"\n  Sellbird Dashboard running on port {port}. "
            f"Open this link to unlock it:\n\n    {url}\n"
        )
        print(
            f"  The token is stored in {token_store.path} (owner-only). Keep the link"
        )
        print("  private; anyone with it can use the dashboard. Press Ctrl+C to stop.\n")
    else:
        print(
            f"\n  Sellbird Dashboard running on port {port}. "
            "The unlock link is suppressed in production logs.\n"
        )
    if os.name == "nt":
        print("  Windows: the token file is protected by your folder's permissions,")
        print("  not POSIX file modes.\n")
    from sellbird import dashboard_instance
    dashboard_instance.write(DB_PATH.parent, host=bind, port=port, instance=INSTANCE_ID)
    try:
        uvicorn.run(app, host=bind, port=port, log_level="warning",
                    proxy_headers=False, server_header=False, date_header=False)
    finally:
        dashboard_instance.remove(DB_PATH.parent, instance=INSTANCE_ID)
