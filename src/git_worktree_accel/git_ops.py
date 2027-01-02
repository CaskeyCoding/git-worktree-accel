"""The only way this package runs Git: a fixed list of commands that cannot write."""

from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path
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
    ("diff-index", "--cached", "--name-only", "-z"),
    ("diff-tree", "-r", "-z", "--raw"),
    ("for-each-ref",),
    ("log",),
    ("ls-files", "-s", "-v", "-z"),
    ("ls-remote", "--symref"),
    ("merge-base",),
    ("rev-list", "--left-right", "--count"),
    ("rev-list", "--ignore-missing", "--stdin"),
    ("rev-parse",),
    ("status", "--porcelain"),
    ("worktree", "list", "--porcelain", "-z"),
)

# Inherited variables such as GIT_DIR, GIT_WORK_TREE or GIT_INDEX_FILE point Git
# at another repository, so none are passed on except the ones that choose
# which user and system config files to read, and how to start ssh.
KEPT_GIT_VARIABLES = frozenset({
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_NOSYSTEM",
    "GIT_CONFIG_SYSTEM",
    "GIT_EXEC_PATH",
    "GIT_SSH",
    "GIT_SSH_COMMAND",
    "GIT_SSH_VARIANT",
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


def _off_limits(folder: str) -> tuple[str, bool]:
    """Return the folder, or the whole checkout around it, and whether it is a checkout."""
    folder = os.path.realpath(folder)
    current = folder
    while True:
        if os.path.lexists(os.path.join(current, ".git")):
            return norm_path(current), True
        parent = os.path.dirname(current)
        if parent == current:
            return norm_path(folder), False
        current = parent


@lru_cache(maxsize=None)
def _usable_folders(search: str, avoid: tuple[str, ...]) -> tuple[str, ...]:
    blocked = [_off_limits(folder) for folder in avoid]
    usable = []
    for raw in search.split(os.pathsep):
        folder = raw.strip('"')
        if not os.path.isabs(folder):
            continue  # an empty or relative entry depends on the current folder
        real = norm_path(os.path.realpath(folder))
        if not any(real == root or (whole and real.startswith(root.rstrip(os.sep) + os.sep)) for root, whole in blocked):
            usable.append(folder)
    return tuple(usable)


def program_folders(*targets: str | os.PathLike[str]) -> tuple[str, ...]:
    """Return the PATH folders to look for programs in.

    Windows looks in the current folder first, so a cloned repository could supply
    its own git.exe. This leaves out the current folder, each target, and anything
    in the checkouts they belong to.
    """
    avoid = (os.getcwd(), *(os.path.abspath(os.fspath(target)) for target in targets))
    return _usable_folders(os.environ.get("PATH", ""), avoid)


def find_program(name: str, *targets: str | os.PathLike[str], suffixes: tuple[str, ...] = (".exe",)) -> str | None:
    """Return a program's absolute path, or None. ``suffixes`` applies on Windows only."""
    for folder in program_folders(*targets):
        for suffix in suffixes if os.name == "nt" else ("",):
            candidate = os.path.join(folder, name + suffix)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


def find_git_exe(target: str | os.PathLike[str]) -> str:
    """Resolve Git to an absolute path. A git.bat or git.cmd is never used."""
    found = find_program("git", target)
    if found:
        return found
    if os.name == "nt":
        for candidate in (
            r"C:\Program Files\Git\cmd\git.exe",
            r"C:\Program Files (x86)\Git\cmd\git.exe",
        ):
            if os.path.isfile(candidate):
                return candidate
    raise GitError("git was not found on PATH, not counting the current folder and the repository")


def git_env(config: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return an environment that cannot redirect Git, prompt, or take optional locks."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_") or k.upper() in KEPT_GIT_VARIABLES}
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_ASKPASS="",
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
                [os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe"), "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=15, check=False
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
    stdin: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run one read-only Git command. Raise GitError unless it exits with a code in ``ok``."""
    allowed = any(tuple(args[: len(prefix)]) == prefix for prefix in READ_ONLY_COMMANDS)
    if not allowed or any(arg.startswith("--output") for arg in args):
        raise ValueError(f"Refused a Git command that is not on the read-only list: {list(args)!r}")
    # "git config" must report the real settings, so it runs without overrides.
    overrides = None if args[0] == "config" else {**SAFE_CONFIG, **(config or {})}

    try:
        proc = subprocess.Popen(
            [find_git_exe(repo_path), "-C", os.fspath(repo_path), *args],
            stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            # Git starts ssh and other helpers by name, so they get the same folders.
            env={**git_env(overrides), "PATH": os.pathsep.join(program_folders(repo_path))},
        )
    except (OSError, ValueError) as exc:
        raise GitError(f"could not start git: {exc}") from exc
    try:
        out, err = proc.communicate(stdin, timeout=_timeout)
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


def ask_remote(repo_path: str | os.PathLike[str]) -> tuple[str, dict[str, str]]:
    """Ask ``origin`` for its default branch and its branches now. Nothing is fetched.

    Raises GitError if the answer is not complete, because then nothing is confirmed.
    """
    def setting(key: str) -> str:
        return run_git(repo_path, ["config", "--null", "--get", key], ok=(0, 1)).stdout

    # Without this check Git would read "origin" as the name of a folder.
    if not setting("remote.origin.url"):
        raise GitError("no remote named origin is configured")
    config = {"protocol.ext.allow": "never"}
    if not any(k.upper() in ("GIT_SSH", "GIT_SSH_COMMAND") for k in os.environ) and not setting("core.sshCommand"):
        config["core.sshCommand"] = "ssh -o BatchMode=yes"  # fail instead of asking for a password
    args = ["ls-remote", "--symref", "--upload-pack=git-upload-pack", "origin", "HEAD", "refs/heads/*"]
    default = ""
    branches: dict[str, str] = {}
    for line in run_git(repo_path, args, config=config).stdout.split("\n"):
        value, _, name = line.partition("\t")
        if name == "HEAD" and value.startswith("ref: refs/heads/"):
            default = value.removeprefix("ref: refs/heads/")
        elif name.startswith("refs/heads/"):
            branches[name.removeprefix("refs/heads/")] = value
    if default not in branches:
        raise GitError("the remote does not say which branch is its default")
    return default, branches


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
