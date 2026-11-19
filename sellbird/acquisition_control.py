"""Validated, backup-first edits to the daily acquisition configuration."""

import os
import stat
import tempfile
import uuid
from pathlib import Path
from typing import Any

import yaml

from sellbird.config import DailyWorkflowConfig
from sellbird.textio import read_user_text

WORKFLOW_FIELDS = set(DailyWorkflowConfig.model_fields)
EMAIL_SETTING_FIELDS = {"max_daily_sends", "max_hourly_sends",
                        "min_send_interval_minutes"}
MAX_DAILY_SENDS = 5


def _atomic_write(path: Path, content: str, mode: int) -> None:
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        if os.name != "nt":
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def update_acquisition_config(path: Path, values: dict[str, Any]) -> dict[str, Any]:
    """Validate and atomically save only supported acquisition settings.

    The original file is copied to a unique, permission-preserving backup
    before replacement. Unrelated configuration values are retained.
    """
    if not isinstance(values, dict) or not values:
        raise ValueError("No acquisition settings were provided")
    unknown = set(values) - WORKFLOW_FIELDS - EMAIL_SETTING_FIELDS
    if unknown:
        raise ValueError("Unsupported acquisition setting(s): " + ", ".join(sorted(unknown)))

    raw = read_user_text(path)
    data = yaml.safe_load(raw) or {}
    if not isinstance(data, dict):
        raise TypeError(f"{path.name} must contain a YAML mapping")

    workflow = data.get("daily_workflow") or {}
    if not isinstance(workflow, dict):
        raise TypeError("daily_workflow must be a YAML mapping")
    updated = DailyWorkflowConfig.model_validate({**workflow, **{
        key: value for key, value in values.items() if key in WORKFLOW_FIELDS
    }})

    email_values = {key: value for key, value in values.items()
                    if key in EMAIL_SETTING_FIELDS}
    if email_values:
        channels = data.setdefault("channels", {})
        if not isinstance(channels, dict):
            raise ValueError("channels must be a YAML mapping")
        email = channels.setdefault("email", {})
        if not isinstance(email, dict):
            raise ValueError("channels.email must be a YAML mapping")
        merged_email = {**email, **email_values}
        from sellbird.config import EmailChannelConfig
        validated_email = EmailChannelConfig.model_validate(merged_email)
        if ("max_daily_sends" in email_values
                and validated_email.max_daily_sends > MAX_DAILY_SENDS):
            raise ValueError("max_daily_sends must be an integer from 0 to 5")
        for key in email_values:
            email[key] = getattr(validated_email, key)

    data["daily_workflow"] = updated.model_dump(mode="json")
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    backup = path.with_name(f"{path.name}.{uuid.uuid4().hex[:12]}.bak")
    _atomic_write(backup, raw, mode)
    _atomic_write(
        path,
        yaml.safe_dump(data, default_flow_style=False, sort_keys=False, allow_unicode=True),
        mode,
    )
    return {
        **updated.model_dump(mode="json"),
        **{
            key: data.get("channels", {}).get("email", {}).get(key, default)
            for key, default in (
                ("max_daily_sends", 50),
                ("max_hourly_sends", 5),
                ("min_send_interval_minutes", 30),
            )
        },
        "backup": backup.name,
    }
