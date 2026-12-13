"""The old ``harvey`` command: says it moved, then runs ``rflow``."""

import sys
from pathlib import Path

from harvey import NOTICE


def _find_rflow():
    """An editable install made before the rename only maps the ``harvey``
    package, so after a plain ``git pull`` Python can't see ``rflow``
    until ``pip install -e .`` runs again. It sits next to this package in
    the same checkout, so point Python at the checkout."""
    try:
        import rflow  # noqa: F401 — the import tests editable-install availability
    except ModuleNotFoundError:
        checkout = Path(__file__).resolve().parent.parent
        if (checkout / "rflow" / "__init__.py").is_file():
            sys.path.insert(0, str(checkout))


def main():
    print(NOTICE, file=sys.stderr)
    _find_rflow()
    from rflow.cli import main as rflow_main
    sys.argv[0] = "rflow"
    return rflow_main()
