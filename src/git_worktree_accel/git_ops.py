"""The only way this package runs Git: a fixed list of commands that cannot write."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import subprocess
from typing import Iterable, Mapping, Sequence

DEFAULT_TIMEOUT = 30.0
REPARSE_POINT_FLAG = 0x400

# Each command must start with one of these. Anything else is refused, so a
# command that changes a repository cannot be added by accident.
READ_ONLY_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("config", "--null", "--get"),
    ("config", "--null", "--name-only", "--get-regexp"),
    ("diff-tree", "-r", "-z", "--raw"),
    ("for-each-ref",),
    ("log",),
    ("ls-files", "-s", "-v", "-z"),
    ("merge-base",),
    ("rev-list", "--left-right", "--count"),
    ("rev-parse",),
    ("status", "--porcelain"),
    ("worktree", "list", "--porcelain", "-z"),
)

# Inherited variables such as GIT_DIR, GIT_WORK_TREE or GIT_INDEX_FILE point Git
# at another repository, so none are passed on except the ones that choose
# which user and system config files to read.
KEPT_GIT_VARIABLES = frozenset({
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_NOSYSTEM",
    "GIT_CONFIG_SYSTEM",
    "GIT_EXEC_PATH",
})

# Any command that reads the index can start the fsmonitor daemon or hook, which
# writes inside .git. Both caches can also hide a change.
SAFE_CONFIG = {"core.fsmonitor": "false", "core.untrackedCache": "false"}

_timeout: float | None = DEFAULT_TIMEOUT


class GitError(RuntimeError):
    """A Git command failed, so its answer is unknown."""


def set_git_timeout(seconds: float) -> None:
    """Set the limit for each Git command. 0 removes the limit."""
    global _timeout
    _timeout = seconds or None


def norm_path(path: str | os.PathLike[str]) -> str:
    """Case- and separator-normalized absolute path for reliable comparisons."""
    return os.path.normcase(os.path.normpath(os.path.abspath(os.fspath(path))))


def is_link_stat(st: os.stat_result) -> bool:
    """Return True for a symlink, or a Windows junction or other reparse point."""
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
    raise GitError("git was not found on PATH")


def git_env(config: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return an environment that cannot redirect Git, prompt, or take optional locks."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_") or k.upper() in KEPT_GIT_VARIABLES}
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GCM_INTERACTIVE="never",
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_GRAFT_FILE=os.devnull,
        GIT_NO_LAZY_FETCH="1",
        LC_ALL="C",
    )
    if config:
        env["GIT_CONFIG_COUNT"] = str(len(config))
        for idx, (key, value) in enumerate(config.items()):
            env[f"GIT_CONFIG_KEY_{idx}"] = key
            env[f"GIT_CONFIG_VALUE_{idx}"] = value
    return env


def _stop_process_tree(proc: subprocess.Popen[str]) -> None:
    """Stop Git. On Windows git.exe can be a launcher, so stop its children as well."""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=15, check=False
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    proc.kill()
    try:
        proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def run_git(
    repo_path: str | os.PathLike[str],
    args: Sequence[str],
    *,
    ok: Iterable[int] = (0,),
    config: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run one read-only Git command. Raise GitError unless it exits with a code in ``ok``."""
    allowed = any(tuple(args[: len(prefix)]) == prefix for prefix in READ_ONLY_COMMANDS)
    if not allowed or any(arg.startswith("--output") for arg in args):
        raise ValueError(f"Refused a Git command that is not on the read-only list: {list(args)!r}")
    # "git config" must report the real settings, so it runs without overrides.
    overrides = None if args[0] == "config" else {**SAFE_CONFIG, **(config or {})}

    try:
        proc = subprocess.Popen(
            [find_git_exe(), "-C", os.fspath(repo_path), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            env=git_env(overrides),
        )
    except (OSError, ValueError) as exc:
        raise GitError(f"could not start git: {exc}") from exc
    try:
        out, err = proc.communicate(timeout=_timeout)
    except subprocess.TimeoutExpired:
        _stop_process_tree(proc)
        raise GitError(
            f"git {args[0]} timed out after {_timeout:g} s (raise the limit with --git-timeout)"
        ) from None
    except BaseException:
        proc.kill()
        raise
    if proc.returncode not in ok:
        detail = err.strip().splitlines()
        raise GitError(f"git {args[0]} failed: {detail[0] if detail else f'exit {proc.returncode}'}")
    return subprocess.CompletedProcess(list(args), proc.returncode, out, err)


def filter_overrides(repo_path: str | os.PathLike[str]) -> dict[str, str]:
    """Config that stops ``git status`` from running programs the repository configures.

    A clean filter such as Git LFS can write inside .git. Without it, a file
    whose timestamp changed is reported as modified, which is the safe answer.
    """
    config: dict[str, str] = {}
    res = run_git(repo_path, ["config", "--null", "--name-only", "--get-regexp", r"^filter\."], ok=(0, 1))
    for key in res.stdout.split("\0"):
        if key.endswith((".clean", ".smudge", ".process")):
            config[key] = ""
        elif key.endswith(".required"):
            config[key] = "false"
    return config


def resolve_git_common_dir(repo_path: str | os.PathLike[str]) -> Path:
    """Resolve the ``.git`` directory shared by a repository and its worktrees."""
    out = run_git(repo_path, ["rev-parse", "--path-format=absolute", "--git-common-dir"]).stdout
    return Path(out.rstrip("\n"))


def discover_repos(roots: Iterable[str | os.PathLike[str]]) -> list[str]:
    """Find main checkouts (folders with a real ``.git`` directory) in each root.

    Skips linked worktrees, ``.wt*`` folders, and linked folders.
    """
    found: dict[str, str] = {}

    def add_if_primary(candidate: str) -> None:
        try:
            st = os.lstat(os.path.join(candidate, ".git"))
        except OSError:
            return
        if stat.S_ISDIR(st.st_mode) and not is_link_stat(st):
            found.setdefault(norm_path(os.path.realpath(candidate)), os.path.abspath(candidate))

    for root in roots:
        raw = os.path.expanduser(os.fspath(root))
        add_if_primary(raw)
        try:
            with os.scandir(raw) as it:
                entries = sorted(it, key=lambda e: e.name.lower())
        except OSError as exc:
            raise GitError(f"could not read {raw}: {exc.strerror}") from exc
        for entry in entries:
            if entry.name.startswith((".wt", "..wt")):
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode) and not is_link_stat(st):
                add_if_primary(entry.path)
    return list(found.values())
