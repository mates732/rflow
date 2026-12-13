#!/usr/bin/env python3
"""Stage only the approved application secrets for a production Compose mount."""

from __future__ import annotations

import argparse
import os
import tempfile
from pathlib import Path

from dotenv import dotenv_values

MAIL_KEYS = (
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_USERNAME",
    "SMTP_PASSWORD",
    "IMAP_HOST",
    "IMAP_PORT",
    "IMAP_USERNAME",
    "IMAP_PASSWORD",
)
COMMON_KEYS = (
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "TELEGRAM_ALLOWED_CHAT_IDS",
    *MAIL_KEYS,
)
BACKEND_KEYS = {
    "sqlite": (),
    "postgres": ("RFLOW_DATABASE_URL", "RFLOW_AUTHORIZER_DATABASE_URL"),
}
DESTINATION_ROOT = Path("/etc/rflow/secrets")


def _encoded(value: str) -> str:
    if "\x00" in value:
        raise ValueError("Secret values cannot contain NUL bytes.")
    return '"' + (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    ) + '"'


def stage_runtime_secrets(
    source: Path,
    destination: Path,
    backend: str,
    *,
    owner_uid: int | None = None,
    group_id: int | None = None,
) -> int:
    """Write a filtered, mode-0440 env file without exposing values."""
    if backend not in BACKEND_KEYS:
        raise ValueError("backend must be sqlite or postgres")
    if source.is_symlink() or not source.is_file():
        raise ValueError("source must be an existing regular env file")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("refusing to overwrite an existing secret file")
    if not destination.parent.is_dir() or destination.parent.is_symlink():
        raise ValueError("destination directory must already exist and not be a symlink")

    parsed = dotenv_values(source)
    selected_keys = (*COMMON_KEYS, *BACKEND_KEYS[backend])
    missing = [
        key for key in selected_keys
        if not (parsed.get(key) or "").strip()
    ]
    if missing:
        raise ValueError("required secret keys are missing: " + ", ".join(missing))

    content = "".join(
        f"{key}={_encoded(str(parsed[key]))}\n"
        for key in selected_keys
        if parsed.get(key) is not None
    )
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".rflow-env.", dir=destination.parent,
    )
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o440)
        if owner_uid is not None or group_id is not None:
            os.fchown(
                descriptor,
                -1 if owner_uid is None else owner_uid,
                -1 if group_id is None else group_id,
            )
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.link(temporary, destination)
        temporary.unlink()
        directory_fd = os.open(destination.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if temporary.exists():
            temporary.unlink()
    return sum(parsed.get(key) is not None for key in selected_keys)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument(
        "--backend", choices=tuple(BACKEND_KEYS), required=True,
    )
    parser.add_argument(
        "--destination",
        type=Path,
        default=DESTINATION_ROOT / "rflow.env",
    )
    parser.add_argument("--group-id", type=int, default=2000)
    args = parser.parse_args(argv)

    if os.geteuid() != 0:
        parser.error("run as root so the staged file can be owned by root")
    try:
        destination = args.destination.absolute()
        if destination.parent != DESTINATION_ROOT:
            raise ValueError("destination must be directly under /etc/rflow/secrets")
        for path in (*reversed(destination.parents), destination.parent):
            if path.is_symlink():
                raise ValueError("secret destination paths must not contain symlinks")
        count = stage_runtime_secrets(
            args.source,
            destination,
            args.backend,
            owner_uid=0,
            group_id=args.group_id,
        )
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(f"Staged {count} approved secret entries; values were not displayed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
