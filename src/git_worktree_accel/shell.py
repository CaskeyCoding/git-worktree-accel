"""Quote the commands this tool prints, or refuse when a name could paste wrongly."""

from __future__ import annotations

import os
import re
from typing import Sequence

# A name is printed in a command only if every character is one of these. PowerShell,
# Git Bash and POSIX shells all read them the same way inside the quotes used below.
_SAFE_NAME = re.compile(r"[A-Za-z0-9 ._/\\:-]+")
_LEADING_DASH = re.compile(r"(?:^|[/\\])-")
_PLAIN = re.compile(r"[A-Za-z0-9._/:=-]+")


def is_safe_name(name: str) -> bool:
    """Return True if a path or branch name can be printed in a command."""
    return bool(_SAFE_NAME.fullmatch(name)) and not _LEADING_DASH.search(name)


def quote(value: str) -> str:
    """Quote one argument. Raise ValueError for a character outside the short safe list."""
    if _PLAIN.fullmatch(value):
        return value
    if not _SAFE_NAME.fullmatch(value):
        raise ValueError(f"no command can be printed for {value!r}")
    return f'"{value}"' if os.name == "nt" else f"'{value}'"


def git_command(repo: str, args: Sequence[str]) -> str:
    """Return a printable ``git -C <repo> ...`` command. Nothing here runs it."""
    values = [repo, *args]
    if os.name == "nt":
        values = [v.replace("\\", "/") for v in values]  # a shell can drop a backslash
    return " ".join(["git", "-C", *map(quote, values)])


def display(text: str) -> str:
    """Escape control characters so a file name cannot change the report's layout."""
    return "".join(ch if ch.isprintable() else ascii(ch)[1:-1] for ch in text)
