"""Module entry point for ``python -m git_worktree_accel``."""

from __future__ import annotations

import sys

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
