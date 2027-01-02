"""Quote the commands this tool prints, so they paste correctly."""

from __future__ import annotations

import os
import re
import shlex
from typing import Sequence

_PLAIN = re.compile(r"[A-Za-z0-9_./:=-]+")
# Inside double quotes these are special in PowerShell, Git Bash or cmd.exe.
_NEEDS_SINGLE = frozenset("\"$`!%\u201c\u201d\u201e")
_PS_SINGLE_QUOTES = re.compile("(['\u2018\u2019\u201a\u201b])")


def quote(value: str, *, windows: bool | None = None) -> str:
    """Quote one argument for PowerShell and Git Bash on Windows, or a POSIX shell."""
    if _PLAIN.fullmatch(value):
        return value
    if not (os.name == "nt" if windows is None else windows):
        return shlex.quote(value)
    if not _NEEDS_SINGLE.intersection(value):
        return f'"{value}"'
    return "'" + _PS_SINGLE_QUOTES.sub(r"\1\1", value) + "'"


def git_command(repo: str, args: Sequence[str]) -> str:
    """Return a printable ``git -C <repo> ...`` command. Nothing here runs it."""
    if os.name == "nt":
        repo = repo.replace("\\", "/")  # Git Bash drops an unquoted backslash
    return " ".join(["git", "-C", quote(repo), *(quote(a) for a in args)])
