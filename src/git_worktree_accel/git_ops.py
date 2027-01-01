"""Safe, non-interactive Git subprocess helpers and repository discovery."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import subprocess
from typing import Iterable, Sequence

DEFAULT_READ_TIMEOUT = 30.0
# Adding or removing a large worktree on Windows can take minutes, and stopping
# it part way leaves a partial folder, so writes get a much longer limit.
DEFAULT_WRITE_TIMEOUT = 600.0
REPARSE_POINT_FLAG = 0x400

READ_ONLY_SUBCOMMANDS = frozenset({
    "cherry",
    "config",
    "for-each-ref",
    "log",
    "ls-files",
    "merge-base",
    "merge-tree",
    "remote",
    "rev-list",
    "rev-parse",
    "status",
    "symbolic-ref",
    "version",
    "worktree",
})

BANNED_SUBCOMMANDS = frozenset({
    "branch",
    "checkout",
    "clean",
    "fetch",
    "gc",
    "pull",
    "push",
    "rebase",
    "reset",
    "stash",
    "switch",
})


_timeout_override: float | None = None


class GitTimeoutError(subprocess.TimeoutExpired):
    """A Git command that was stopped because it ran past the time limit."""

    def __str__(self) -> str:
        name = " ".join(str(part) for part in self.cmd[:2])
        return f"git {name} timed out after {self.timeout:g} s (raise the limit with --git-timeout)"


def set_git_timeout(seconds: float | None) -> None:
    """Set one limit for every Git command. None restores the defaults, 0 removes the limit."""
    global _timeout_override
    _timeout_override = seconds


def _effective_timeout(timeout: float | None, read_only: bool) -> float | None:
    if timeout is None:
        timeout = _timeout_override
    if timeout is None:
        timeout = DEFAULT_READ_TIMEOUT if read_only else DEFAULT_WRITE_TIMEOUT
    return timeout or None


def _stop_process_tree(proc: subprocess.Popen[str]) -> None:
    """Stop Git. On Windows git.exe can be a launcher, so stop its children as well."""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    proc.kill()
    try:
        proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def norm_path(path: str | os.PathLike[str]) -> str:
    """Case- and separator-normalized absolute path for reliable comparisons."""
    return os.path.normcase(os.path.normpath(os.path.abspath(os.fspath(path))))


def is_link_stat(st: os.stat_result) -> bool:
    """Return True if stat result represents a symlink or Windows reparse point/junction."""
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & REPARSE_POINT_FLAG)


def find_git_exe() -> str:
    """Resolve the git executable without invoking a shell."""
    found = shutil.which("git")
    if found:
        return found
    if os.name == "nt":
        for candidate in (
            r"C:\Program Files\Git\cmd\git.exe",
            r"C:\Program Files (x86)\Git\cmd\git.exe",
        ):
            if os.path.isfile(candidate):
                return candidate
    raise FileNotFoundError("git executable not found on PATH")


def git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return a non-interactive environment so automated git calls never hang."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    env["GIT_PAGER"] = "cat"
    env["LC_ALL"] = "C"
    if extra:
        env.update(extra)
    return env


def run_git(
    repo_path: str | os.PathLike[str] | None,
    args: Sequence[str],
    *,
    git_exe: str | None = None,
    timeout: float | None = None,
    no_optional_locks: bool = False,
    read_only: bool = False,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute git with ``shell=False`` and safety guards.

    Raises GitTimeoutError when the command runs past its limit.
    """
    if not args:
        raise ValueError("git args must not be empty")
    subcmd = args[0]
    if subcmd in BANNED_SUBCOMMANDS:
        raise ValueError(f"Refused unsafe git subcommand: {subcmd!r}")
    if read_only:
        if subcmd not in READ_ONLY_SUBCOMMANDS:
            raise ValueError(f"Refused non-read-only git subcommand: {subcmd!r}")
        is_prune_preview = list(args[1:3]) == ["prune", "--dry-run"]
        if subcmd == "worktree" and not is_prune_preview and (len(args) < 2 or args[1] != "list"):
            raise ValueError(f"Refused mutating git worktree subcommand: {list(args)!r}")
        if subcmd == "config" and not any(flag in args[1:] for flag in ("--get", "--get-all", "--list", "-l")):
            raise ValueError(f"Refused mutating git config invocation: {list(args)!r}")
        if subcmd == "remote" and (len(args) < 2 or args[1] != "get-url"):
            raise ValueError(f"Refused non-read-only git remote subcommand: {list(args)!r}")
        if subcmd == "merge-tree" and (len(args) < 2 or args[1] != "--write-tree"):
            raise ValueError(f"Refused unexpected git merge-tree invocation: {list(args)!r}")

    exe = git_exe or find_git_exe()
    cmd: list[str] = [exe]
    if no_optional_locks:
        cmd.append("--no-optional-locks")
    if repo_path is not None:
        cmd.extend(["-C", os.fspath(repo_path)])
    cmd.extend(args)

    limit = _effective_timeout(timeout, read_only)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env if env is not None else git_env(),
        shell=False,
    )
    try:
        out, err = proc.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        _stop_process_tree(proc)
        raise GitTimeoutError(list(args), limit or 0.0) from None
    except BaseException:
        proc.kill()
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def resolve_git_common_dir(
    repo_path: str | os.PathLike[str],
    *,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> Path | None:
    """Resolve the absolute common ``.git`` directory for a repo or linked worktree."""
    res = run_git(
        repo_path,
        ["rev-parse", "--git-common-dir"],
        git_exe=git_exe,
        no_optional_locks=True,
        read_only=True,
        env=env,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return None
    raw = res.stdout.strip()
    if os.path.isabs(raw):
        return Path(raw).resolve()
    return (Path(repo_path) / raw).resolve()


def resolve_repo_toplevel(
    path: str | os.PathLike[str],
    *,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> Path | None:
    """Resolve the working-tree root containing ``path``, or None if not in a git repo."""
    res = run_git(
        path,
        ["rev-parse", "--show-toplevel"],
        git_exe=git_exe,
        no_optional_locks=True,
        read_only=True,
        env=env,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return None
    return Path(res.stdout.strip()).resolve()


def discover_repos(
    roots: Iterable[str | os.PathLike[str]] = (),
    explicit_repos: Iterable[str | os.PathLike[str]] = (),
) -> list[str]:
    """Discover primary git checkouts (directories containing a real ``.git`` directory).

    Skips linked worktrees (where ``.git`` is a file), worktree container folders
    (``.wt*``), and symlinked or junctioned directories.
    """
    found: list[str] = []
    seen: set[str] = set()

    def add_if_primary(candidate: str) -> None:
        git_entry = os.path.join(candidate, ".git")
        try:
            st = os.lstat(git_entry)
        except OSError:
            return
        if not stat.S_ISDIR(st.st_mode) or is_link_stat(st):
            return
        key = norm_path(os.path.realpath(candidate))
        if key not in seen:
            seen.add(key)
            found.append(os.path.abspath(candidate))

    for repo in explicit_repos:
        raw = os.path.expanduser(os.fspath(repo)) if repo else ""
        if raw and os.path.isdir(raw):
            add_if_primary(raw)

    for root in roots:
        raw = os.path.expanduser(os.fspath(root)) if root else ""
        if not raw or not os.path.isdir(raw):
            continue
        # If the root itself is a primary repo, include it too.
        add_if_primary(raw)
        try:
            with os.scandir(raw) as it:
                entries = sorted(it, key=lambda e: e.name.lower())
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith(".wt") or entry.name.startswith("..wt"):
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if is_link_stat(st) or not stat.S_ISDIR(st.st_mode):
                continue
            add_if_primary(entry.path)

    return found
