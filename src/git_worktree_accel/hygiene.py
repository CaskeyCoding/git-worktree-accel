"""Judge which worktrees and branches are safe to remove, and print the commands.

This module never changes a repository. Every check adds a reason to keep an
entry, and an entry is called safe only if every check ran and found none.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
import os
from pathlib import Path
import re
import stat
from typing import Callable, Sequence

from .agents import infer_agent_hint
from .git_ops import (
    GitError, ask_remote, filter_overrides, is_link_stat, norm_path, resolve_git_common_dir, run_git,
)  # fmt: skip
from .shell import display, git_command, is_safe_name

DEFAULT_STALE_DAYS = 14.0
DEFAULT_WORKERS = 8
PATHS_SHOWN = 10

# Files in a worktree's private Git folder that exist only during an operation.
OPERATION_FILES = {
    "rebase-merge": "rebase",
    "rebase-apply": "rebase or am",
    "MERGE_HEAD": "merge",
    "CHERRY_PICK_HEAD": "cherry-pick",
    "REVERT_HEAD": "revert",
    "BISECT_LOG": "bisect",
    "BISECT_START": "bisect",
    "sequencer": "cherry-pick or revert",
    "NOTES_MERGE_PARTIAL": "notes merge",
}
IN_USE_CAUTION = "check that no agent is using it, because one that has just started there looks the same"
NO_COMMAND_NOTE = (
    "no command printed: a name has characters that a shell could read differently, so {} by hand"
)
AUTOSTASH_FILES = ("MERGE_AUTOSTASH", "rebase-merge/autostash", "rebase-apply/autostash")


@dataclass
class Blocker:
    """One reason not to call an entry safe."""

    code: str
    text: str
    paths: list[str] = field(default_factory=list)


@dataclass
class Entry:
    kind: str  # "worktree" | "branch"
    path: str | None
    branch: str | None
    head: str
    agent_hint: str = ""
    locked: str | None = None
    safe: bool = False
    reason: str = ""
    blockers: list[Blocker] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)  # removes if safe, otherwise only inspects or saves
    command_note: str = ""  # says why no command is printed
    git_dir: str | None = field(default=None, repr=False)
    merged_as: str | None = None  # "ancestor" | "landed"
    upstream_gone: bool = False


@dataclass
class PrimaryStatus:
    path: str
    branch: str
    behind: int | None = None
    ahead: int | None = None
    changed_files: int | None = None
    stale_reasons: list[str] = field(default_factory=list)


@dataclass
class RepoReport:
    path: str
    compared_with: str | None = None
    remote_problem: str | None = None  # why origin could not confirm anything
    primary: PrimaryStatus | None = None
    entries: list[Entry] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass
class Context:
    """What every check needs to know about the repository."""

    repo: str
    common_dir: Path
    default_branch: str | None
    base_ref: str | None
    remote_problem: str | None
    confirmed: list[str]  # commits that origin's branches point to now
    stash_count: int
    active_paths: dict[str, str]
    active_error: str | None
    busy_branches: dict[str, str]
    unsupported: str | None = None

    @property
    def base_label(self) -> str:
        return re.sub(r"^refs/(remotes|heads)/", "", self.base_ref or "")


# --- reading the repository -------------------------------------------------


def _local_default_branch(repo: str) -> str | None:
    """Guess the default branch from local refs, for a report that origin cannot confirm."""
    prefix = "refs/remotes/origin/"
    res = run_git(repo, ["rev-parse", "--symbolic-full-name", "--verify", "--quiet", f"{prefix}HEAD"], ok=(0, 1))
    target = res.stdout.rstrip("\n")
    if target.startswith(prefix) and target != f"{prefix}HEAD":
        return target[len(prefix):]
    refs = run_git(repo, ["for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes/origin"]).stdout.split("\n")
    return next((b for b in ("main", "master") if f"{prefix}{b}" in refs or f"refs/heads/{b}" in refs), None)


def confirm_remote(repo: str) -> tuple[str | None, str | None, str | None, list[str]]:
    """Return ``(default branch, its tracking ref, problem, confirmed commits)``.

    A remote-tracking ref counts only if origin says now that its branch is at the
    same commit. Anything else could be out of date.
    """
    problem = None
    branches: dict[str, str] = {}
    try:
        default, branches = ask_remote(repo)
    except GitError as exc:
        default, problem = _local_default_branch(repo), str(exc)
    prefix = "refs/remotes/origin/"
    tracking = {}
    for line in run_git(repo, ["for-each-ref", "--format=%(refname)%00%(objectname)", prefix]).stdout.split("\n"):
        ref, _, commit = line.partition("\0")
        tracking[ref.removeprefix(prefix)] = commit
    confirmed = sorted({commit for name, commit in branches.items() if tracking.get(name) == commit})
    base_ref = prefix + default if default in tracking else None
    if problem is None and tracking.get(default or "") != branches[default or ""]:
        problem = f"origin/{default} has changed since the last fetch, so run git fetch and report again"
    return default, base_ref, problem, confirmed


def list_worktrees(repo: str) -> list[dict[str, str]]:
    """Return ``git worktree list`` records. The first is always the main checkout."""
    out = run_git(repo, ["worktree", "list", "--porcelain", "-z"]).stdout
    records = []
    for block in out.split("\0\0"):
        fields = [line.partition(" ") for line in block.split("\0") if line]
        if fields:
            records.append({key: value for key, _, value in fields})
    return records


def _count_stashes(repo: str) -> int:
    if not run_git(repo, ["for-each-ref", "--format=%(refname)", "refs/stash"]).stdout.strip():
        return 0
    args = ["log", "--walk-reflogs", "-z", "--format=%H", "--no-show-signature", "refs/stash", "--"]
    return max(1, len(run_git(repo, args).stdout.replace("\0", " ").split()))  # the log can be missing


def _has_split_index(git_dir: Path) -> bool:
    """Git updates the timestamp of a shared index file whenever it reads one."""
    return any(git_dir.glob("sharedindex.*"))


def _unreachable(ctx: Context, commits: set[str]) -> list[str]:
    """Return these commits, and their ancestors, that no local or confirmed remote branch holds."""
    wanted = sorted(c for c in commits if c.strip("0"))
    if not wanted:
        return []
    lines = "\n".join([*wanted, *(f"^{c}" for c in ctx.confirmed)]) + "\n"
    args = ["rev-list", "--ignore-missing", "--stdin", "--not", "--branches"]
    return run_git(ctx.repo, args, stdin=lines).stdout.split()


def _read_text(path: Path) -> str:
    """Return a small Git state file's text, or an empty string if it does not exist."""
    try:
        return path.read_text(encoding="utf-8", errors="surrogateescape").strip()
    except (FileNotFoundError, NotADirectoryError):
        return ""


def _private_git_dirs(common_dir: Path) -> list[Path]:
    root = common_dir / "worktrees"
    return [common_dir, *(sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else [])]


def _find_busy_branches(common_dir: Path) -> dict[str, str]:
    """Map each branch that an unfinished rebase or bisect will return to, to that operation."""
    busy: dict[str, str] = {}
    for git_dir in _private_git_dirs(common_dir):
        for name in ("rebase-merge", "rebase-apply"):
            text = _read_text(git_dir / name / "head-name") + "\n" + _read_text(git_dir / name / "update-refs")
            for ref in re.findall(r"^refs/heads/(.+)$", text, re.MULTILINE):
                busy[ref] = "rebase"
        start = _read_text(git_dir / "BISECT_START")
        if start:
            busy[start] = "bisect"
    return busy


# --- checks -----------------------------------------------------------------
# Each takes (context, entry) and returns reasons to keep the entry. A check
# that cannot finish raises, and the caller records that as a reason too.

CheckResult = list[Blocker]


def check_location(ctx: Context, entry: Entry) -> CheckResult:
    """The folder, Git's entry for it, and Git's view of it must all agree."""
    assert entry.path is not None
    try:
        os.scandir(entry.path).close()
    except FileNotFoundError:
        return [Blocker("moved-or-missing", "the folder is not there; it may have been moved or deleted by hand")]
    except OSError as exc:
        return [Blocker("moved-or-missing", f"the folder cannot be read: {exc.strerror}")]
    query = ["rev-parse", "--path-format=absolute"]
    wanted = ["--absolute-git-dir", "--git-common-dir", "--show-toplevel"]
    try:
        out = run_git(entry.path, [*query, *wanted]).stdout.split("\n")[:-1]
        if len(out) != len(wanted):  # a path contains a line break, so ask for each one alone
            out = [run_git(entry.path, [*query, item]).stdout[:-1] for item in wanted]
    except GitError as exc:
        return [Blocker("moved-or-missing", f"the folder is not a working worktree: {exc}")]
    if len(out) == 3:
        git_dir, common_dir, top = out
        points_back = _read_text(Path(git_dir) / "gitdir")
        if points_back and not os.path.isabs(points_back):
            points_back = os.path.join(git_dir, points_back)
        if (
            points_back
            and os.path.realpath(common_dir) == os.path.realpath(ctx.common_dir)
            and norm_path(os.path.realpath(top)) == norm_path(os.path.realpath(entry.path))
            and norm_path(os.path.realpath(os.path.dirname(points_back))) == norm_path(os.path.realpath(entry.path))
            and os.path.realpath(git_dir) != os.path.realpath(common_dir)
        ):
            entry.git_dir = git_dir
            return []
    return [Blocker("moved-or-missing", "the folder belongs to a different worktree or repository")]


def check_lock(ctx: Context, entry: Entry) -> CheckResult:
    if entry.locked is None:
        return []
    return [Blocker("locked", f"locked: {entry.locked}" if entry.locked else "locked")]


def check_files(ctx: Context, entry: Entry) -> CheckResult:
    """Look for changes, untracked files, ignored files, and edits that Git hides."""
    assert entry.path is not None and entry.git_dir is not None
    if _has_split_index(Path(entry.git_dir)):
        return [Blocker("split-index", "it uses a split index, which cannot be read without updating a timestamp")]
    res = run_git(
        entry.path,
        ["status", "--porcelain", "-z", "--ignored", "--untracked-files=normal", "--ignore-submodules=all"],
        config=filter_overrides(entry.path),
    )
    changed: list[str] = []
    ignored: list[str] = []
    records = iter(res.stdout.split("\0"))
    for record in records:
        if not record:
            continue
        code, path = record[:2], record[3:]
        (ignored if code == "!!" else changed).append(path)
        if "R" in code or "C" in code:
            next(records, None)  # the old name of a renamed file
    if entry.head.strip("0"):
        # The status above leaves out submodules, so compare the index itself too.
        args = ["diff-index", "--cached", "--name-only", "-z", "--ignore-submodules=none", "--no-renames", "HEAD", "--"]
        staged = run_git(entry.path, args).stdout.split("\0")
        changed += [path for path in staged if path and path not in changed]
    found = []
    if changed:
        found.append(Blocker("changes", f"{len(changed)} changed, staged or untracked path(s)", sorted(changed)))
    if ignored:
        found.append(
            Blocker("ignored-files", f"{len(ignored)} gitignored path(s) would be deleted too", sorted(ignored))
        )

    hidden: list[str] = []
    submodules: list[str] = []
    for record in run_git(entry.path, ["ls-files", "-s", "-v", "-z"]).stdout.split("\0"):
        if not record:
            continue
        meta, _, path = record.partition("\t")
        tag, mode = meta.split(" ")[:2]
        if mode == "160000":
            submodules.append(path)
        # "S" marks skip-worktree and a lowercase tag marks assume-unchanged. A
        # marked file that is absent, as in a sparse checkout, has no edits.
        elif (tag == "S" or tag.islower()) and os.path.lexists(os.path.join(entry.path, path)):
            hidden.append(path)
    if hidden:
        found.append(
            Blocker("hidden-edits", f"{len(hidden)} file(s) marked skip-worktree or assume-unchanged", hidden)
        )
    if submodules:
        found.append(Blocker("submodule", f"{len(submodules)} submodule(s)", submodules))
    return found


def check_nested(ctx: Context, entry: Entry) -> CheckResult:
    """Look on disk, at every depth, for repositories and folders Git would not list."""
    assert entry.path is not None and entry.git_dir is not None
    nested: list[str] = []
    linked: list[str] = []
    root_device = os.stat(entry.path).st_dev
    pending = [entry.path]
    while pending:
        folder = pending.pop()
        names: set[str] = set()
        with os.scandir(folder) as it:
            for item in it:
                name = item.name.lower()
                names.add(name)
                if name == ".git" and folder != entry.path:
                    nested.append(os.path.relpath(folder, entry.path))
                st = item.stat(follow_symlinks=False)
                if stat.S_ISLNK(st.st_mode):
                    continue  # removing a worktree removes the link, not its target
                if is_link_stat(st) and stat.S_ISDIR(st.st_mode):
                    linked.append(os.path.relpath(item.path, entry.path))
                elif stat.S_ISDIR(st.st_mode):
                    if os.name != "nt" and st.st_dev != root_device:
                        linked.append(os.path.relpath(item.path, entry.path))
                    elif name != ".git":
                        pending.append(item.path)
        if {"head", "objects", "refs"} <= names:
            nested.append(os.path.relpath(folder, entry.path))
    found = []
    if nested:
        found.append(Blocker("nested-repository", f"{len(nested)} repository folder(s) inside it", sorted(nested)))
    if linked:
        found.append(Blocker("linked-folder", f"{len(linked)} junction(s) or mounted folder(s)", sorted(linked)))
    if (Path(entry.git_dir) / "modules").exists():
        found.append(Blocker("submodule", "it still stores a submodule's repository"))
    return found


def check_operation(ctx: Context, entry: Entry) -> CheckResult:
    if entry.kind == "branch":
        busy = ctx.busy_branches.get(entry.branch or "")
        return [Blocker("in-progress", f"a {busy} that involves this branch is not finished")] if busy else []
    assert entry.git_dir is not None
    git_dir = Path(entry.git_dir)
    found = []
    running = sorted({label for name, label in OPERATION_FILES.items() if os.path.lexists(git_dir / name)})
    if running:
        found.append(Blocker("in-progress", f"unfinished {', '.join(running)}"))
    if any(os.path.lexists(git_dir / name) for name in AUTOSTASH_FILES):
        found.append(Blocker("stash", "an autostash that was not applied yet"))
    refs = git_dir / "refs"
    if refs.is_dir() and any(p.is_file() for p in refs.rglob("*")):
        found.append(Blocker("private-refs", "it has refs that exist only in this worktree"))
    return found


def check_stash(ctx: Context, entry: Entry) -> CheckResult:
    """Any stash could belong to any entry: Git records a branch name, which can change, and no folder."""
    if not ctx.stash_count:
        return []
    text = f"the repository has {ctx.stash_count} stash(es), and Git does not record which worktree made them"
    return [Blocker("stash", text)]


def check_history(ctx: Context, entry: Entry) -> CheckResult:
    """Look for commits that only the logs deleted with this entry still name.

    Commits that were amended, reset away or left behind by a switch are like this.
    """
    commits: set[str] = set()
    logs = []
    if entry.git_dir:
        git_dir = Path(entry.git_dir)
        logs.append(git_dir / "logs" / "HEAD")
        for path in git_dir.glob("*_HEAD"):  # ORIG_HEAD, FETCH_HEAD and similar
            commits.update(re.findall(r"^[0-9a-f]{40,64}\b", _read_text(path), re.MULTILINE))
    if entry.branch:
        logs.append(ctx.common_dir / "logs" / "refs" / "heads" / entry.branch)
    for log in logs:
        for pair in re.findall(r"^([0-9a-f]{40,64}) ([0-9a-f]{40,64}) ", _read_text(log), re.MULTILINE):
            commits.update(pair)
    checked_out = entry.head if entry.branch is None else None  # check_merged reports this one
    lost = [commit for commit in _unreachable(ctx, commits) if commit != checked_out]
    if not lost:
        return []
    text = f"{len(lost)} earlier commit(s) are on no local branch or confirmed remote branch, only in its history"
    return [Blocker("lost-commits", text, lost)]


def _changed_files(raw: str) -> set[tuple[str, str, str]]:
    """Parse ``--raw -z`` output into ``(new mode, new blob, path)``."""
    found = set()
    tokens = iter(raw.split("\0"))
    for token in tokens:
        meta = token.lstrip("\n")
        if meta.startswith(":"):
            _, mode, _, blob, _ = meta.split(" ")
            found.add((mode, blob, next(tokens)))
    return found


def _has_landed(repo: str, head: str, base_ref: str) -> bool:
    """Return True if the base branch has held the exact final version of every changed file.

    This recognizes squash merges by comparing blob ids. It needs no trial
    merge, which would write objects.
    """
    res = run_git(repo, ["merge-base", head, base_ref], ok=(0, 1))
    fork = res.stdout.strip()
    if res.returncode or not fork:
        return False
    raw = ["--raw", "--no-abbrev", "--no-renames"]
    wanted = _changed_files(run_git(repo, ["diff-tree", "-r", "-z", *raw, fork, head]).stdout)
    if not wanted:
        return False
    log = ["log", "-z", *raw, "--first-parent", "-m", "--format=", "--no-show-signature", "--no-color"]
    return wanted <= _changed_files(run_git(repo, [*log, f"{fork}..{base_ref}", "--"]).stdout)


def check_merged(ctx: Context, entry: Entry) -> CheckResult:
    """Only a confirmed merge passes. Anything unknown is a reason to keep the entry."""
    if not entry.head.strip("0"):
        return [Blocker("not-merged", "it has no commits, so nothing can be confirmed as merged")]
    found = []
    if entry.branch is None:
        if _unreachable(ctx, {entry.head}):
            text = f"commit {entry.head} is not on any local branch or confirmed remote branch"
            found.append(Blocker("unsaved-commit", text))
    if ctx.remote_problem:
        found.append(Blocker("unconfirmed-remote", f"could not confirm with the remote: {ctx.remote_problem}"))
    if ctx.base_ref is None:
        found.append(Blocker("not-merged", "no default branch on origin to compare with"))
        return found
    args = ["merge-base", "--is-ancestor", entry.head, ctx.base_ref]
    if run_git(ctx.repo, args, ok=(0, 1)).returncode == 0:
        entry.merged_as = "ancestor"
    elif _has_landed(ctx.repo, entry.head, ctx.base_ref):
        entry.merged_as = "landed"
        if entry.kind == "branch":
            found.append(
                Blocker(
                    "needs-force",
                    f"its changes are on {ctx.base_label}, but its commits are not, so git branch -d would refuse",
                )
            )
    else:
        text = f"not confirmed as merged into {ctx.base_label}"
        if entry.upstream_gone:
            text += "; its remote branch is gone, which does not prove that it was merged"
        found.append(Blocker("not-merged", text))
    return found


def check_in_use(ctx: Context, entry: Entry) -> CheckResult:
    assert entry.path is not None
    found = []
    if entry.branch and entry.branch in {"main", "master", ctx.default_branch}:
        found.append(Blocker("default-branch", "it has the default branch checked out"))
    here, root = norm_path(os.path.realpath(os.getcwd())), norm_path(os.path.realpath(entry.path))
    if here == root or here.startswith(root.rstrip(os.sep) + os.sep):
        found.append(Blocker("in-use", "you are running this command from inside it"))
    active = ctx.active_paths.get(norm_path(entry.path))
    if active:
        found.append(Blocker("in-use", f"open in Orca ({active})"))
    if ctx.active_error:
        found.append(Blocker("in-use", f"could not ask Orca which worktrees are open: {ctx.active_error}"))
    return found


Check = Callable[[Context, Entry], CheckResult]
WORKTREE_CHECKS: tuple[Check, ...] = (
    check_lock, check_files, check_nested, check_operation, check_stash, check_history, check_merged, check_in_use,
)  # fmt: skip
BRANCH_CHECKS: tuple[Check, ...] = (check_operation, check_stash, check_history, check_merged)


# --- judging ----------------------------------------------------------------


def _inspect_commands(ctx: Context, entry: Entry) -> list[str]:
    """Commands that look at an entry or save its work. None of them removes anything."""
    codes = {b.code for b in entry.blockers}
    commands: list[str] = []
    if "unsaved-commit" in codes:
        commands.append(git_command(ctx.repo, ["branch", f"rescue-{entry.head[:12]}", entry.head]))
    lost = [commit for b in entry.blockers if b.code == "lost-commits" for commit in b.paths]
    if lost:
        commands.append(git_command(ctx.repo, ["log", "--oneline", "--no-walk", *lost[:PATHS_SHOWN]]))
    if entry.path and "moved-or-missing" in codes:
        commands.append(git_command(ctx.repo, ["worktree", "list", "--verbose"]))
    elif entry.path:
        commands.append(git_command(entry.path, ["status", "--ignored"]))
    if "stash" in codes:
        commands.append(git_command(ctx.repo, ["stash", "list"]))
    if codes & {"not-merged", "needs-force"} and ctx.base_ref and entry.head.strip("0"):
        tip = f"refs/heads/{entry.branch}" if entry.branch else entry.head
        commands.append(git_command(ctx.repo, ["log", "--oneline", f"{ctx.base_ref}..{tip}"]))
    if not commands and entry.branch:
        commands.append(git_command(ctx.repo, ["log", "--oneline", "-5", f"refs/heads/{entry.branch}"]))
    return commands


def _remove_commands(ctx: Context, entry: Entry) -> list[str]:
    """The conservative commands, which Git itself refuses if it sees unsaved work."""
    commands = []
    if entry.path:
        commands.append(git_command(ctx.repo, ["worktree", "remove", entry.path]))
    if entry.branch and entry.merged_as == "ancestor":
        commands.append(git_command(ctx.repo, ["branch", "-d", entry.branch]))
    return commands


def judge(ctx: Context, entry: Entry) -> Entry:
    """Run every check. The entry is safe only if all of them ran and found nothing."""
    checks = WORKTREE_CHECKS if entry.kind == "worktree" else BRANCH_CHECKS

    def attempt(check: Check) -> None:
        try:
            entry.blockers += check(ctx, entry)
        except Exception as exc:  # an unfinished check must never read as a pass
            name = check.__name__.removeprefix("check_").replace("_", " ")
            entry.blockers.append(Blocker("unknown", f"the {name} check could not finish: {exc}"))

    if ctx.unsupported:
        entry.blockers.append(Blocker("unknown", ctx.unsupported))
    if entry.kind == "worktree":
        attempt(check_location)
        if entry.git_dir is None:
            checks = (check_lock, check_stash, check_merged)
    for check in checks:
        attempt(check)

    entry.safe = not entry.blockers
    if entry.safe:
        how = "merged into" if entry.merged_as == "ancestor" else "squash-merged: every changed file is on"
        entry.reason = f"{how} {ctx.base_label}"
        if entry.kind == "worktree":
            entry.reason += "; no changed, staged, untracked or ignored files found"
            if entry.branch and entry.merged_as == "landed":
                entry.reason += " (the branch is kept, because git branch -d would refuse it)"
            entry.reason += f"; {IN_USE_CAUTION}"
    else:
        entry.reason = "; ".join(b.text for b in entry.blockers)
    if all(is_safe_name(name) for name in (ctx.repo, entry.path, entry.branch, ctx.base_label) if name):
        entry.commands = (_remove_commands if entry.safe else _inspect_commands)(ctx, entry)
    else:
        entry.command_note = NO_COMMAND_NOTE.format("remove it" if entry.safe else "look at it")
    return entry


def _unlisted_entries(ctx: Context, listed: list[dict[str, str]]) -> list[Entry]:
    """Find Git's worktree entries that ``git worktree list`` skips because they are damaged."""
    known = {norm_path(rec.get("worktree", "")) for rec in listed}
    found = []
    for git_dir in _private_git_dirs(ctx.common_dir)[1:]:
        target = _read_text(git_dir / "gitdir")
        if target and not os.path.isabs(target):
            target = os.path.join(git_dir, target)
        if not target or norm_path(os.path.dirname(target)) not in known:
            text = f"Git's entry {git_dir.name} does not say where its folder is"
            entry = Entry("worktree", str(git_dir), None, "", reason=text)
            entry.blockers.append(Blocker("moved-or-missing", text))
            if is_safe_name(ctx.repo):
                entry.commands = [git_command(ctx.repo, ["worktree", "list", "--verbose"])]
            else:
                entry.command_note = NO_COMMAND_NOTE.format("look at it")
            found.append(entry)
    return found


def inspect_primary(
    record: dict[str, str], common_dir: Path, default_branch: str | None, base_ref: str | None, stale_days: float
) -> PrimaryStatus:
    """Describe the main checkout. It is never offered for removal."""
    path = record["worktree"]
    branch = record.get("branch", "").removeprefix("refs/heads/") or ("(bare)" if "bare" in record else "(detached)")
    status = PrimaryStatus(path=path, branch=branch)
    if "bare" in record:
        return status
    if not _has_split_index(common_dir):
        args = ["status", "--porcelain", "-z", "--untracked-files=normal", "--ignore-submodules=all"]
        status.changed_files = run_git(path, args, config=filter_overrides(path)).stdout.count("\0")
    if default_branch and branch != default_branch:
        status.stale_reasons.append(f"not on {default_branch}")
    if base_ref and record.get("HEAD", "").strip("0"):
        out = run_git(path, ["rev-list", "--left-right", "--count", f"{base_ref}...{record['HEAD']}"]).stdout.split()
        status.behind, status.ahead = int(out[0]), int(out[1])
        if status.behind:
            status.stale_reasons.append(f"{status.behind} commit(s) behind {base_ref.split('/', 2)[2]}")
        dates = [
            datetime.fromisoformat(
                run_git(path, ["log", "-1", "--format=%cI", "--no-show-signature", ref, "--"]).stdout.strip()
            )
            for ref in (base_ref, record["HEAD"])
        ]
        lag = (dates[0] - dates[1]).total_seconds() / 86400
        if lag >= stale_days:
            status.stale_reasons.append(f"{lag:.0f} days older")
    return status


def inspect_repo(
    repo_path: str | os.PathLike[str],
    *,
    active_paths: dict[str, str] | None = None,
    active_error: str | None = None,
    stale_days: float = DEFAULT_STALE_DAYS,
    workers: int = DEFAULT_WORKERS,
) -> RepoReport:
    """Report on every linked worktree and local branch of one repository."""
    asked = os.path.abspath(os.fspath(repo_path))
    report = RepoReport(path=asked)
    try:
        common_dir = resolve_git_common_dir(asked)
        listed = list_worktrees(asked)
        repo = report.path = os.path.normpath(listed[0]["worktree"])
        default_branch, base_ref, report.remote_problem, confirmed = confirm_remote(asked)
        storage = run_git(asked, ["config", "--null", "--get", "extensions.refStorage"], ok=(0, 1)).stdout.strip("\0")
        ctx = Context(
            repo=repo,
            common_dir=common_dir,
            default_branch=default_branch,
            base_ref=base_ref,
            remote_problem=report.remote_problem,
            confirmed=confirmed,
            stash_count=_count_stashes(asked),
            active_paths=active_paths or {},
            active_error=active_error,
            busy_branches=_find_busy_branches(common_dir),
        )
        if storage not in ("", "files"):
            ctx.unsupported = f"this repository stores refs as {storage}, which the checks cannot read fully"
        report.compared_with = ctx.base_label or None

        entries = []
        for rec in listed[1:]:
            branch = rec.get("branch", "").removeprefix("refs/heads/") or None
            entries.append(
                Entry("worktree", rec["worktree"], branch, rec.get("HEAD", ""),
                      infer_agent_hint(rec["worktree"], branch), rec.get("locked"))
            )  # fmt: skip
        checked_out = {rec.get("branch") for rec in listed}
        by_branch = {e.branch: e for e in entries if e.branch}
        fmt = "--format=%(refname)%00%(objectname)%00%(upstream:track)"
        for line in run_git(asked, ["for-each-ref", fmt, "refs/heads"]).stdout.split("\n")[:-1]:
            ref, head, track = line.split("\0")
            branch = ref.removeprefix("refs/heads/")
            if ref not in checked_out and branch not in {"main", "master", default_branch}:
                by_branch[branch] = Entry("branch", None, branch, head, infer_agent_hint("", branch))
                entries.append(by_branch[branch])
            if branch in by_branch:
                by_branch[branch].upstream_gone = track == "[gone]"

        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            report.entries = list(pool.map(lambda e: judge(ctx, e), entries))
        report.entries += _unlisted_entries(ctx, listed)
        report.errors += [
            f"{e.path or e.branch}: {b.text}" for e in report.entries for b in e.blockers if b.code == "unknown"
        ]
        report.primary = inspect_primary(listed[0], common_dir, default_branch, base_ref, stale_days)
    except (GitError, OSError, ValueError, KeyError, IndexError) as exc:
        report.errors.append(str(exc))
    return report


# --- printing ---------------------------------------------------------------


def format_report_text(reports: Sequence[RepoReport], *, verbose: bool = False) -> str:
    lines = ["Git worktree report (nothing was changed; this tool never runs the commands it prints)"]
    for rep in reports:
        lines += ["", f"Repository: {display(rep.path)}"]
        if rep.primary:
            state = "; ".join(rep.primary.stale_reasons) or "up to date"
            changed = rep.primary.changed_files
            extra = "" if changed is None else f", {changed} changed file(s)"
            lines.append(f"  Main checkout: {display(rep.primary.branch)}, {state}{extra}")
        if rep.remote_problem:
            lines.append(f"  Could not confirm with the remote: {display(rep.remote_problem)}")
        elif rep.compared_with:
            lines.append(f"  Compared with: {display(rep.compared_with)}, confirmed with the remote just now")
        if rep.entries:
            safe = sum(e.safe for e in rep.entries)
            lines.append(f"  Safe to remove: {safe} of {len(rep.entries)}")
        elif not rep.errors:
            lines.append("  No linked worktrees or extra branches.")
        for entry in sorted(rep.entries, key=lambda e: (not e.safe, e.kind != "worktree")):
            lines.append("")
            hint = f" ({entry.agent_hint})" if entry.agent_hint not in ("", "git-worktree") else ""
            lines.append(f"  {'SAFE' if entry.safe else 'KEEP'} {entry.kind} {display(entry.path or entry.branch or '')}{hint}")
            if entry.path and entry.branch:
                lines.append(f"    branch: {display(entry.branch)}")
            if verbose and entry.head:
                lines.append(f"    commit: {entry.head}")
            if entry.safe:
                lines.append(f"    why: {display(entry.reason)}")
            for blocker in entry.blockers:
                lines.append(f"    why: {display(blocker.text)}")
                lines += [f"      {display(path)}" for path in blocker.paths[:PATHS_SHOWN]]
                if len(blocker.paths) > PATHS_SHOWN:
                    lines.append(f"      ... and {len(blocker.paths) - PATHS_SHOWN} more")
            if entry.commands:
                lines.append("    to remove it:" if entry.safe else "    to look closer or save work:")
            lines += [f"      {command}" for command in entry.commands]
            if entry.command_note:
                lines.append(f"    {entry.command_note}")
        lines += [f"  Error: {display(err)}" for err in rep.errors]
    return "\n".join(lines)
