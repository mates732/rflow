"""Harvey is now rFlow.

This package only keeps the old ``harvey`` command and ``python -m harvey``
working for a while after the rename, including for clones that ran
``git pull`` without reinstalling. Everything lives in ``rflow``.
"""

NOTICE = ("Harvey is now rFlow. Run `pip install -e .` once, then use `rflow` "
          "instead of `harvey`. The `harvey` command will be removed in a later release.")
