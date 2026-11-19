"""Load Docker-mounted secrets into the process environment without printing them."""

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

SECRET_ENV_FILE = Path("/run/secrets/sellbird-env")
PRODUCTION_KEYS = (
    "SELLBIRD_DATABASE_URL",
    "SELLBIRD_AUTHORIZER_DATABASE_URL",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "TELEGRAM_ALLOWED_CHAT_IDS",
)


def main() -> None:
    if os.environ.get("SELLBIRD_ENV", "").strip().lower() == "production":
        if not SECRET_ENV_FILE.is_file():
            raise SystemExit("Required Docker secret sellbird-env is unavailable.")
        load_dotenv(SECRET_ENV_FILE, override=False)
        missing = [
            key for key in PRODUCTION_KEYS if not os.environ.get(key, "").strip()
        ]
        if missing:
            raise SystemExit(
                "Production secrets are missing required keys: " + ", ".join(missing)
            )
    if len(sys.argv) < 2:
        raise SystemExit("No application command was provided.")
    os.execvpe(sys.argv[1], sys.argv[1:], os.environ)


if __name__ == "__main__":
    main()
