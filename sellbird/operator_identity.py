"""Single primary operator identity stored beside the local state database."""

import errno
import json
import os
import stat
from pathlib import Path


class OperatorIdentityError(RuntimeError):
    """The local primary-operator configuration is unsafe or invalid."""


def operator_config_path(db_path: str | Path) -> Path:
    from sellbird import storage

    if storage.manages_schema(str(db_path)):
        from sellbird.workspace_home import current_home

        return current_home().data_dir / "operator.json"
    return Path(db_path).expanduser().parent / "operator.json"


def read_primary_operator(db_path: str | Path) -> str:
    """Read one private operator name; no team or assignment data is supported."""
    path = operator_config_path(db_path)
    if os.name == "nt" and path.is_symlink():
        raise OperatorIdentityError("primary operator config must not be a symbolic link")
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return ""
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise OperatorIdentityError(
                "primary operator config must not be a symbolic link") from exc
        raise OperatorIdentityError("primary operator config cannot be read") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OperatorIdentityError("primary operator config must be a regular file")
        if hasattr(os, "geteuid") and info.st_uid != os.geteuid():
            raise OperatorIdentityError("primary operator config must be owned by this user")
        if os.name != "nt" and info.st_mode & 0o077:
            raise OperatorIdentityError("primary operator config must be private (mode 0600)")
        if info.st_nlink != 1:
            raise OperatorIdentityError("primary operator config must not have hard links")
        if info.st_size > 4096:
            raise OperatorIdentityError("primary operator config is too large")
        raw = os.read(fd, 4097)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise OperatorIdentityError(
                "primary operator config must not be a symbolic link") from exc
        raise OperatorIdentityError("primary operator config cannot be read") from exc
    finally:
        os.close(fd)
    if len(raw) > 4096:
        raise OperatorIdentityError("primary operator config is too large")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise OperatorIdentityError("primary operator config cannot be read") from exc
    if not isinstance(data, dict) or set(data) != {"name"}:
        raise OperatorIdentityError("primary operator config must contain only a name")
    name = data.get("name")
    if (not isinstance(name, str) or not name.strip() or len(name.strip()) > 200
            or any(ord(char) < 32 for char in name)):
        raise OperatorIdentityError("primary operator name must contain 1 to 200 characters")
    return name.strip()
