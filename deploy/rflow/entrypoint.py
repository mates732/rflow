"""Load Docker-mounted secrets into the process environment without printing them."""

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

SECRET_ENV_FILE = Path("/run/secrets/rflow-env")
PRODUCTION_POSTGRES_KEYS = (
    "RFLOW_DATABASE_URL",
    "RFLOW_AUTHORIZER_DATABASE_URL",
)
PRODUCTION_COMMON_KEYS = (
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "TELEGRAM_ALLOWED_CHAT_IDS",
)
PRODUCTION_KEYS = (*PRODUCTION_POSTGRES_KEYS, *PRODUCTION_COMMON_KEYS)


def mail_configuration_problem(email, env) -> str | None:
    """Return missing environment keys for an enabled mail provider."""
    if not getattr(email, "enabled", False):
        return None

    provider = getattr(email, "provider", "")
    required = {
        "instantly": (("INSTANTLY_API_KEY", getattr(env, "instantly_api_key", "")),),
        "gmail": (
            ("GMAIL_CLIENT_ID", getattr(env, "gmail_client_id", "")),
            ("GMAIL_CLIENT_SECRET", getattr(env, "gmail_client_secret", "")),
        ),
        "microsoft": (
            ("M365_CLIENT_ID", getattr(env, "m365_client_id", "")),
            ("M365_TENANT_ID", getattr(env, "m365_tenant_id", "")),
        ),
        "smtp": (
            ("SMTP_HOST", getattr(env, "smtp_host", "")),
            ("SMTP_USERNAME", getattr(env, "smtp_username", "")),
            ("SMTP_PASSWORD", getattr(env, "smtp_password", "")),
        ),
    }
    if provider not in required:
        return "unsupported enabled mail provider"
    missing = [key for key, value in required[provider] if not str(value or "").strip()]
    if missing:
        return "missing required keys: " + ", ".join(missing)
    if provider == "smtp":
        for key, port in (
            ("SMTP_PORT", getattr(env, "smtp_port", 587)),
            ("IMAP_PORT", getattr(env, "imap_port", 993)),
        ):
            if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
                return key + " must be a valid TCP port"
        imap_host = getattr(env, "imap_host", "") or getattr(env, "smtp_host", "")
        imap_username = getattr(env, "imap_username", "") or getattr(env, "smtp_username", "")
        imap_password = getattr(env, "imap_password", "") or getattr(env, "smtp_password", "")
        if not all((imap_host, imap_username, imap_password)):
            return "SMTP provider requires complete IMAP connection settings"
    return None


def _validate_production_mail() -> None:
    try:
        from rflow.config import load_config, load_env

        config = load_config()
        env = load_env()
    except Exception as error:
        raise SystemExit(
            f"Production application configuration is invalid ({type(error).__name__})."
        ) from None
    problem = mail_configuration_problem(config.channels.email, env)
    if problem:
        raise SystemExit("Production mail configuration is incomplete: " + problem)


def _validate_production_sqlite() -> None:
    import sqlite3

    from rflow.state import MIGRATIONS
    from rflow.storage import database_locator

    configured = os.environ["RFLOW_SQLITE_PATH"]
    locator = database_locator(configured)
    path = Path(locator)
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    try:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version != len(MIGRATIONS):
            raise SystemExit(
                f"Production SQLite schema must be v{len(MIGRATIONS)}; found v{version}."
            )
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise SystemExit("Production SQLite integrity check failed.")
    finally:
        connection.close()


def main() -> None:
    if os.environ.get("RFLOW_ENV", "").strip().lower() == "production":
        if not SECRET_ENV_FILE.is_file():
            raise SystemExit("Required Docker secret rflow-env is unavailable.")
        load_dotenv(SECRET_ENV_FILE, override=False)
        sqlite_path = os.environ.get("RFLOW_SQLITE_PATH", "").strip()
        database_url = os.environ.get("RFLOW_DATABASE_URL", "").strip()
        if sqlite_path and database_url:
            raise SystemExit(
                "Production must configure exactly one database backend."
            )
        required_keys = (
            (*PRODUCTION_COMMON_KEYS,)
            if sqlite_path else (*PRODUCTION_POSTGRES_KEYS, *PRODUCTION_COMMON_KEYS)
        )
        missing = [
            key for key in required_keys if not os.environ.get(key, "").strip()
        ]
        if missing:
            raise SystemExit(
                "Production secrets are missing required keys: " + ", ".join(missing)
            )
        if sqlite_path:
            _validate_production_sqlite()
        _validate_production_mail()
    if len(sys.argv) < 2:
        raise SystemExit("No application command was provided.")
    os.execvpe(sys.argv[1], sys.argv[1:], os.environ)


if __name__ == "__main__":
    main()
