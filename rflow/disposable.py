"""Guards for operations limited to marked disposable database copies."""

from __future__ import annotations

import tempfile
from pathlib import Path

DISPOSABLE_MARKER_SUFFIX = ".rflow-disposable"
DISPOSABLE_MARKER_CONTENT = "R FLOW disposable verification copy\n"


def validate_disposable_copy(database: Path) -> None:
    target = database.resolve(strict=True)
    temp_root = Path(tempfile.gettempdir()).resolve()
    marker = Path(str(database) + DISPOSABLE_MARKER_SUFFIX)
    if (
        database.is_symlink()
        or not target.is_relative_to(temp_root)
        or not marker.is_file()
        or marker.read_text(encoding="utf-8") != DISPOSABLE_MARKER_CONTENT
    ):
        raise ValueError(
            "operation is allowed only on a marked disposable copy in the temp directory"
        )
