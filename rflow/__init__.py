"""rFlow — the open-source outreach platform that runs on your Claude or Codex subscription."""

import sys

# Fail with a sentence someone can act on, not a SyntaxError from deep inside
# a module. `python3 -m venv` on macOS builds from the system 3.9, so this is
# the single most likely first-run problem.
if sys.version_info < (3, 11):  # pragma: no cover - version guard
    raise RuntimeError(
        f"rFlow needs Python 3.11+, but this is "
        f"{sys.version_info.major}.{sys.version_info.minor} "
        f"({sys.executable}). On macOS `python3` is the system 3.9 — rebuild "
        f"the venv from a newer Python:\n"
        f"    brew install python@3.13\n"
        f"    rm -rf .venv && $(brew --prefix)/bin/python3.13 -m venv .venv\n"
        f"    source .venv/bin/activate && pip install -e ."
    )

# rFlow used to be called Harvey. Honour HARVEY_* settings before any
# module reads its RFLOW_* counterpart at import time (see rflow/legacy.py).
from rflow.legacy import adopt_legacy_env

LEGACY_ENV = adopt_legacy_env()
