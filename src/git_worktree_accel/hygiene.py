"""Parallel-agent Git worktree hygiene scanner (doctor) and safe orphan pruner."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from typing import Iterable, Sequence

from .git_ops import is_link_stat, norm_path, resolve_git_common_dir, run_git

DEFAULT_STALE_DAYS = 14.0
DEFAULT_WORKERS = 8
IGNORED_SCAN_MAX_DEPTH = 3
IGNORED_SCAN_MAX_DIRS = 20000
LOST_FILES_SHOWN = 10
JUNCTION_TAG = 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT

MERGE_REASONS = (
    "ancestor",
    "squash_tree_noop",
    "detached_ancestor",
)

ACTIVE_ORCA_AGENT_STATES = frozenset({
    "working",
    "running",
    "waiting",
    "active",
    "starting",
    "blocked",
})

INACTIVE_ORCA_STATUSES = frozenset({
    "",
    "inactive",
    "archived",
    "closed",
})


@dataclass
class WorktreeEntry:
    path: str
    head: str = ""
    branch: str | None = None
    detached: bool = False
    bare: bool = False
    locked: bool = False
    locked_reason: str = ""
    prunable: bool = False
    prunable_reason: str = ""
    is_primary: bool = False
    agent_hint: str = "git-worktree"
    dirty_count: int | None = None
    merged_into_base: bool | None = None
    merge_reason: str | None = None
    agent_active: bool = False
    removable: bool = False
    category: str = ""
    reason: str = ""


@dataclass
class AdminWorktreeEntry:
    name: str
    admin_path: str
    gitdir_target: str | None = None
    locked: bool = False
    locked_reason: str = ""
    orphan: bool = False
    reason: str = ""


@dataclass
class PrimaryStatus:
    path: str
    branch: str
    default_branch: str | None
    base_ref: str | None
    head_date: str | None
    base_date: str | None
    behind: int | None
    ahead: int | None
    dirty_count: int | None
    head_lag_days: float | None
    is_stale: bool
    stale_reasons: list[str] = field(default_factory=list)


@dataclass
class RepoHygieneReport:
    name: str
    path: str
    primary: PrimaryStatus
    total_worktrees: int
    linked_worktrees: int
    prunable: int
    locked: int
    removable: int
    protected: int
    dirty: int
    detached: int
    unmerged: int
    agent_active: int
    orphan_admin_entries: int = 0
    removable_by_reason: dict[str, int] = field(default_factory=lambda: {r: 0 for r in MERGE_REASONS})
    worktrees: list[WorktreeEntry] = field(default_factory=list)
    admin_entries: list[AdminWorktreeEntry] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass
class PruneAction:
    kind: str  # "prune_metadata" | "remove_worktree"
    target: str
    reason: str
    executed: bool = False
    status: str = "planned"  # "planned" | "done" | "skipped" | "refused" | "incomplete" | "error"
    detail: str = ""
    lost_file_count: int = 0
    lost_files: list[str] = field(default_factory=list)  # first LOST_FILES_SHOWN paths
    commit: str | None = None  # commit that only this entry points to


@dataclass
class RepoPruneReport:
    repo: str
    dry_run: bool
    remove_merged: bool
    actions: list[PruneAction] = field(default_factory=list)
    protected_locked: list[str] = field(default_factory=list)
    skipped_active_or_dirty: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def infer_agent_hint(worktree_path: str, branch: str | None = None) -> str:
    """Infer which coding-agent tool likely created a linked worktree."""
    parts = [p.lower() for p in re.split(r"[\\/]+", os.path.normpath(worktree_path)) if p]
    joined = "/" + "/".join(parts) + "/"
    branch_low = (branch or "").lower()

    if "/.claude/worktrees/" in joined or branch_low.startswith("claude/"):
        return "claude-code"
    if "/.codex/worktrees/" in joined or "/codex/worktrees/" in joined or branch_low.startswith("codex/"):
        return "codex"
    if "/.cursor/worktrees/" in joined or branch_low.startswith("cursor/"):
        return "cursor"
    if "/.orca/" in joined or "/orca/workspaces/" in joined or branch_low.startswith("orca/"):
        return "orca"
    return "git-worktree"


def is_parent_of_any(parent_path: str, candidate_paths: Iterable[str]) -> bool:
    """Return True if parent_path strictly contains another path in candidate_paths."""
    parent_norm = norm_path(parent_path)
    for other in candidate_paths:
        if not other:
            continue
        other_norm = norm_path(other)
        if other_norm == parent_norm:
            continue
        try:
            if os.path.commonpath([parent_norm, other_norm]) == parent_norm:
                return True
        except ValueError:
            continue
    return False


def parse_worktree_porcelain(output: str) -> list[WorktreeEntry]:
    """Parse ``git worktree list --porcelain`` output into WorktreeEntry records."""
    entries: list[WorktreeEntry] = []
    current: WorktreeEntry | None = None

    for raw_line in output.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line:
            if current is not None:
                entries.append(current)
                current = None
            continue
        if line.startswith("worktree "):
            if current is not None:
                entries.append(current)
            current = WorktreeEntry(path=line[len("worktree "):])
        elif current is None:
            continue
        elif line.startswith("HEAD "):
            current.head = line[len("HEAD "):].strip()
        elif line.startswith("branch "):
            ref = line[len("branch "):].strip()
            current.branch = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
        elif line == "detached":
            current.detached = True
        elif line == "bare":
            current.bare = True
        elif line == "locked":
            current.locked = True
        elif line.startswith("locked "):
            current.locked = True
            current.locked_reason = line[len("locked "):].strip()
        elif line == "prunable":
            current.prunable = True
        elif line.startswith("prunable "):
            current.prunable = True
            current.prunable_reason = line[len("prunable "):].strip()

    if current is not None:
        entries.append(current)
    return entries


def scan_admin_worktrees(
    repo_path: str | os.PathLike[str],
    *,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> list[AdminWorktreeEntry]:
    """Inspect ``<git-common-dir>/worktrees`` directly for locked or orphaned metadata."""
    common_dir = resolve_git_common_dir(repo_path, git_exe=git_exe, env=env)
    if common_dir is None:
        return []
    wt_admin_root = common_dir / "worktrees"
    if not wt_admin_root.is_dir():
        return []

    results: list[AdminWorktreeEntry] = []
    for entry in sorted(wt_admin_root.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir():
            continue
        locked_file = entry / "locked"
        locked = locked_file.exists()
        locked_reason = ""
        if locked:
            try:
                locked_reason = locked_file.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                locked_reason = ""

        gitdir_file = entry / "gitdir"
        gitdir_target: str | None = None
        orphan = False
        reason = "ok"
        if not gitdir_file.is_file():
            orphan = True
            reason = "missing-gitdir-file"
        else:
            try:
                raw_target = gitdir_file.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                raw_target = ""
            if not raw_target:
                orphan = True
                reason = "empty-gitdir-file"
            else:
                target_path = Path(raw_target)
                if not target_path.is_absolute():
                    target_path = (entry / target_path).resolve()
                gitdir_target = str(target_path)
                # gitdir points to `<worktree>/.git`
                wt_dir = target_path.parent
                if not wt_dir.is_dir():
                    orphan = True
                    reason = "missing-worktree-dir"
                elif not target_path.exists():
                    orphan = True
                    reason = "missing-worktree-git-pointer"

        results.append(
            AdminWorktreeEntry(
                name=entry.name,
                admin_path=str(entry),
                gitdir_target=gitdir_target,
                locked=locked,
                locked_reason=locked_reason,
                orphan=orphan,
                reason=reason,
            )
        )
    return results


def parse_orca_active_worktrees(payload: dict) -> dict[str, str]:
    """Extract normalized active worktree paths from ``orca worktree ps --json``."""
    result = payload.get("result") if isinstance(payload, dict) else None
    rows = result.get("worktrees") if isinstance(result, dict) else None
    if not isinstance(rows, list):
        return {}

    active: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_path = row.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        if row.get("isArchived"):
            continue
        reasons: list[str] = []
        status = str(row.get("status") or "").strip().lower()
        if status not in INACTIVE_ORCA_STATUSES:
            reasons.append(f"status={status}")
        if row.get("isActive"):
            reasons.append("active")
        if row.get("isPinned"):
            reasons.append("pinned")
        terms = row.get("liveTerminalCount") or 0
        if isinstance(terms, int) and terms > 0:
            reasons.append(f"terms={terms}")
        agents = row.get("agents") or []
        if isinstance(agents, list):
            live_states = sorted({
                str(a.get("state") or "").strip().lower()
                for a in agents
                if isinstance(a, dict)
                and str(a.get("state") or "").strip().lower() in ACTIVE_ORCA_AGENT_STATES
            })
            if live_states:
                reasons.append("agents=" + ",".join(live_states))
        if reasons:
            key = norm_path(raw_path)
            label = "orca:" + ",".join(reasons)
            if key in active:
                if label not in active[key]:
                    active[key] = active[key] + ";" + label
            else:
                active[key] = label
    return active


def load_orca_active_paths(timeout: float = 20.0) -> tuple[dict[str, str], str]:
    """Optionally query ``orca worktree ps --json`` (read-only) for live sessions."""
    env_orca = os.environ.get("ORCA_CLI_COMMAND")
    orca_exe = env_orca if env_orca and os.path.isfile(env_orca) else shutil.which("orca")
    if not orca_exe:
        return {}, "unavailable (orca CLI not on PATH)"
    try:
        proc = subprocess.run(
            [orca_exe, "worktree", "ps", "--json", "--limit", "2000"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {}, f"unavailable ({exc})"
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        detail = err[0] if err else f"exit {proc.returncode}"
        return {}, f"unavailable ({detail})"
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return {}, f"unavailable (invalid JSON: {exc})"
    result = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(result, dict) or not isinstance(result.get("worktrees"), list):
        return {}, "unavailable (unexpected JSON shape)"
    active = parse_orca_active_worktrees(payload)
    return active, f"available ({len(active)} active path(s))"


def detect_default_ref(
    repo_path: str,
    *,
    allow_local_base: bool = False,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> tuple[str | None, str | None]:
    """Return ``(default_branch, base_ref)`` using local git refs only."""
    res = run_git(
        repo_path,
        ["symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"],
        git_exe=git_exe,
        no_optional_locks=True,
        read_only=True,
        env=env,
    )
    if res.returncode == 0:
        ref = res.stdout.strip()
        prefix = "refs/remotes/origin/"
        if ref.startswith(prefix):
            branch = ref[len(prefix):]
            verify = run_git(
                repo_path,
                ["rev-parse", "--verify", "--quiet", ref],
                git_exe=git_exe,
                no_optional_locks=True,
                read_only=True,
                env=env,
            )
            if verify.returncode == 0:
                return branch, f"origin/{branch}"

    for branch in ("main", "master"):
        ref = f"refs/remotes/origin/{branch}"
        verify = run_git(
            repo_path,
            ["rev-parse", "--verify", "--quiet", ref],
            git_exe=git_exe,
            no_optional_locks=True,
            read_only=True,
            env=env,
        )
        if verify.returncode == 0:
            return branch, f"origin/{branch}"

    for branch in ("main", "master"):
        ref = f"refs/heads/{branch}"
        verify = run_git(
            repo_path,
            ["rev-parse", "--verify", "--quiet", ref],
            git_exe=git_exe,
            no_optional_locks=True,
            read_only=True,
            env=env,
        )
        if verify.returncode == 0:
            return branch, (branch if allow_local_base else None)

    return None, None


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _get_commit_iso_date(
    repo_path: str,
    ref: str,
    *,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> str | None:
    res = run_git(
        repo_path,
        ["log", "-1", "--format=%cI", ref],
        git_exe=git_exe,
        no_optional_locks=True,
        read_only=True,
        env=env,
    )
    if res.returncode != 0:
        return None
    return res.stdout.strip() or None


def get_dirty_count(
    worktree_path: str,
    *,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> int | None:
    try:
        res = run_git(
            worktree_path,
            # Explicit, so status.showUntrackedFiles=no cannot hide unsaved work.
            ["status", "--porcelain", "--untracked-files=normal"],
            git_exe=git_exe,
            no_optional_locks=True,
            read_only=True,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    return sum(1 for line in res.stdout.splitlines() if line)


def count_hidden_files(
    worktree_path: str,
    *,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> int | None:
    """Count files on disk whose edits ``git status`` cannot see, or None on failure.

    These are marked skip-worktree or assume-unchanged. Marked files that are
    absent, as in a sparse checkout, hold nothing to lose and are not counted.
    """
    try:
        res = run_git(
            worktree_path,
            ["ls-files", "-v", "-z"],
            git_exe=git_exe,
            no_optional_locks=True,
            read_only=True,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    # "S" marks skip-worktree. A lowercase tag marks assume-unchanged.
    marked = (rec[2:] for rec in res.stdout.split("\0") if rec and (rec[0] == "S" or rec[0].islower()))
    return sum(1 for rel in marked if os.path.lexists(os.path.join(worktree_path, rel)))


def _find_junction(worktree_path: str) -> str | None:
    """Return the first Windows junction at any depth, or None.

    Git leaves junctions behind when it removes a worktree, and does not list
    one whose target is empty, so look on disk instead of asking Git.
    """
    pending = [worktree_path]
    while pending:
        with os.scandir(pending.pop()) as it:
            for entry in it:
                st = entry.stat(follow_symlinks=False)
                if getattr(st, "st_reparse_tag", 0) == JUNCTION_TAG:
                    return os.path.relpath(entry.path, worktree_path)
                if stat.S_ISDIR(st.st_mode) and not is_link_stat(st):
                    pending.append(entry.path)
    return None


def _count_remaining_files(path: str) -> int:
    """Count files left under path without entering junctions or symlinks."""
    count = 0
    pending = [path]
    while pending:
        try:
            with os.scandir(pending.pop()) as it:
                for entry in it:
                    st = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(st.st_mode) and not is_link_stat(st):
                        pending.append(entry.path)
                    else:
                        count += 1
        except OSError:
            continue
    return count


def list_untracked_files(
    worktree_path: str,
    *,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> list[str] | None:
    """List every untracked or gitignored file, or None if Git cannot list them."""
    try:
        res = run_git(
            worktree_path,
            # Without an exclude option, --others includes gitignored files.
            ["ls-files", "--others", "-z"],
            git_exe=git_exe,
            no_optional_locks=True,
            read_only=True,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    return sorted(path for path in res.stdout.split("\0") if path)


def find_ignored_hazards(
    worktree_path: str,
    *,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> list[str]:
    """Detect ignored junctions/symlinks or nested git repos that removal could harm."""
    try:
        res = run_git(
            worktree_path,
            ["status", "--porcelain", "-z", "--ignored", "--untracked-files=normal"],
            git_exe=git_exe,
            no_optional_locks=True,
            read_only=True,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ["ignored-scan-error"]
    if res.returncode != 0:
        return ["ignored-scan-error"]

    hazards: list[str] = []
    dirs_seen = 0

    def walk(abs_path: str, rel: str, depth: int) -> None:
        nonlocal dirs_seen
        try:
            st = os.lstat(abs_path)
        except OSError:
            if "ignored-scan-error" not in hazards:
                hazards.append("ignored-scan-error")
            return
        if is_link_stat(st):
            hazards.append(f"ignored-link:{rel}")
            return
        if not stat.S_ISDIR(st.st_mode):
            if os.path.basename(abs_path) == ".git":
                hazards.append(f"ignored-nested-git:{os.path.dirname(rel) or '.'}")
            return
        dirs_seen += 1
        if dirs_seen > IGNORED_SCAN_MAX_DIRS:
            if "ignored-scan-truncated" not in hazards:
                hazards.append("ignored-scan-truncated")
            return
        if os.path.basename(abs_path) == ".git":
            hazards.append(f"ignored-nested-git:{os.path.dirname(rel) or '.'}")
            return
        if depth >= IGNORED_SCAN_MAX_DEPTH or os.path.basename(abs_path) == "node_modules":
            return
        try:
            with os.scandir(abs_path) as it:
                children = sorted(it, key=lambda e: e.name)
        except OSError:
            return
        for child in children:
            walk(child.path, f"{rel}/{child.name}", depth + 1)

    for record in res.stdout.split("\0"):
        if not record.startswith("!! "):
            continue
        rel = record[3:].rstrip("/")
        if not rel:
            continue
        walk(os.path.join(worktree_path, *rel.split("/")), rel, 0)
    return hazards


def _is_ancestor(
    repo_path: str,
    commit_sha: str,
    base_ref: str,
    *,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> bool | None:
    if not commit_sha or not base_ref:
        return None
    try:
        res = run_git(
            repo_path,
            ["merge-base", "--is-ancestor", commit_sha, base_ref],
            git_exe=git_exe,
            no_optional_locks=True,
            read_only=True,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode == 0:
        return True
    if res.returncode == 1:
        return False
    return None


def _get_tree_oid(
    repo_path: str,
    ref: str,
    *,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> str | None:
    try:
        res = run_git(
            repo_path,
            ["rev-parse", "--verify", "--quiet", f"{ref}^{{tree}}"],
            git_exe=git_exe,
            no_optional_locks=True,
            read_only=True,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    return res.stdout.strip().lower() or None


def _is_squash_tree_noop(
    repo_path: str,
    base_ref: str,
    head_sha: str,
    base_tree_oid: str | None,
    *,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> bool:
    """Confirm that merging head_sha into base_ref is a tree no-op AND git cherry agrees."""
    if not base_tree_oid:
        return False
    mb = run_git(
        repo_path,
        ["merge-base", head_sha, base_ref],
        git_exe=git_exe,
        no_optional_locks=True,
        read_only=True,
        env=env,
    )
    if mb.returncode != 0:
        return False
    mb_oid = mb.stdout.strip().lower()
    if not mb_oid or mb_oid == head_sha.lower():
        return False

    mt = run_git(
        repo_path,
        ["merge-tree", "--write-tree", base_ref, head_sha],
        git_exe=git_exe,
        no_optional_locks=True,
        read_only=True,
        env=env,
    )
    if mt.returncode != 0:
        return False
    mt_lines = [ln.strip().lower() for ln in mt.stdout.splitlines() if ln.strip()]
    if not mt_lines or mt_lines[0] != base_tree_oid.lower():
        return False

    cherry = run_git(
        repo_path,
        ["cherry", base_ref, head_sha],
        git_exe=git_exe,
        no_optional_locks=True,
        read_only=True,
        env=env,
    )
    if cherry.returncode != 0:
        return False
    cherry_lines = [ln.strip() for ln in cherry.stdout.splitlines() if ln.strip()]
    return bool(cherry_lines) and all(ln.startswith("-") for ln in cherry_lines)


def inspect_primary(
    repo_path: str,
    *,
    default_branch: str | None,
    base_ref: str | None,
    stale_days: float = DEFAULT_STALE_DAYS,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> PrimaryStatus:
    br = run_git(
        repo_path,
        ["rev-parse", "--abbrev-ref", "HEAD"],
        git_exe=git_exe,
        no_optional_locks=True,
        read_only=True,
        env=env,
    )
    branch = br.stdout.strip() if br.returncode == 0 and br.stdout.strip() else "UNKNOWN"
    dirty_count = get_dirty_count(repo_path, git_exe=git_exe, env=env)
    head_date = _get_commit_iso_date(repo_path, "HEAD", git_exe=git_exe, env=env)
    base_date = _get_commit_iso_date(repo_path, base_ref, git_exe=git_exe, env=env) if base_ref else None

    behind: int | None = None
    ahead: int | None = None
    if base_ref:
        rl = run_git(
            repo_path,
            ["rev-list", "--left-right", "--count", f"{base_ref}...HEAD"],
            git_exe=git_exe,
            no_optional_locks=True,
            read_only=True,
            env=env,
        )
        if rl.returncode == 0:
            parts = rl.stdout.strip().split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                behind = int(parts[0])
                ahead = int(parts[1])

    head_lag_days: float | None = None
    head_dt = _parse_iso_datetime(head_date)
    base_dt = _parse_iso_datetime(base_date)
    if head_dt is not None and base_dt is not None:
        lag = (base_dt - head_dt).total_seconds() / 86400.0
        head_lag_days = round(max(0.0, lag), 1)

    stale_reasons: list[str] = []
    if default_branch and branch != default_branch:
        stale_reasons.append(f"off-default ({branch}!={default_branch})")
    if behind is not None and behind > 0:
        stale_reasons.append(f"behind {base_ref} by {behind}")
    if head_lag_days is not None and head_lag_days >= stale_days:
        stale_reasons.append(f"head-lag {head_lag_days:.0f}d")

    return PrimaryStatus(
        path=repo_path,
        branch=branch,
        default_branch=default_branch,
        base_ref=base_ref,
        head_date=head_date,
        base_date=base_date,
        behind=behind,
        ahead=ahead,
        dirty_count=dirty_count,
        head_lag_days=head_lag_days,
        is_stale=bool(stale_reasons),
        stale_reasons=stale_reasons,
    )


def classify_worktree(
    wt: WorktreeEntry,
    *,
    repo_path: str,
    default_branch: str | None,
    base_ref: str | None,
    active_paths: dict[str, str],
    base_tree_oid: str | None = None,
    all_worktree_paths: Iterable[str] = (),
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> WorktreeEntry:
    """Classify a single worktree strictly read-only."""
    wt.agent_hint = infer_agent_hint(wt.path, wt.branch)
    protected_branches = {"main", "master"}
    if default_branch:
        protected_branches.add(default_branch)

    key = norm_path(wt.path)
    active_reason = active_paths.get(key)
    if active_reason:
        wt.agent_active = True

    if wt.is_primary:
        wt.category = "protected"
        wt.reason = "primary"
        return wt

    if wt.locked:
        wt.category = "protected"
        wt.reason = f"locked ({wt.locked_reason})" if wt.locked_reason else "locked"
        return wt

    if wt.prunable or not os.path.isdir(wt.path):
        wt.prunable = True
        wt.category = "prunable"
        wt.reason = wt.prunable_reason or "missing-dir"
        return wt

    if wt.bare:
        wt.category = "protected"
        wt.reason = "bare"
        return wt

    if is_parent_of_any(wt.path, all_worktree_paths):
        wt.category = "protected"
        wt.reason = "nested-child-worktrees"
        return wt

    if wt.branch and wt.branch in protected_branches:
        wt.category = "protected"
        wt.reason = f"protected-branch ({wt.branch})"
        return wt

    if active_reason:
        wt.category = "protected"
        wt.reason = active_reason
        return wt

    wt.dirty_count = get_dirty_count(wt.path, git_exe=git_exe, env=env)
    if wt.dirty_count is None:
        wt.category = "dirty"
        wt.reason = "status-error"
        return wt
    if wt.dirty_count > 0:
        wt.category = "dirty"
        wt.reason = f"dirty ({wt.dirty_count})"
        return wt
    hidden = count_hidden_files(wt.path, git_exe=git_exe, env=env)
    if hidden is None:
        wt.category = "dirty"
        wt.reason = "status-error"
        return wt
    if hidden > 0:
        wt.category = "dirty"
        wt.dirty_count = hidden
        wt.reason = f"{hidden} file(s) marked skip-worktree or assume-unchanged, which can hide edits"
        return wt

    if wt.detached or not wt.branch:
        if wt.detached and base_ref:
            merged = _is_ancestor(wt.path, "HEAD", base_ref, git_exe=git_exe, env=env)
            wt.merged_into_base = merged
            if merged is True:
                wt.category = "removable"
                wt.removable = True
                wt.merge_reason = "detached_ancestor"
                wt.reason = f"detached-ancestor-of-{base_ref},clean"
                return wt
        wt.category = "detached"
        wt.removable = False
        wt.reason = (
            f"detached-head (not-merged-into-{base_ref})"
            if wt.merged_into_base is False and base_ref
            else ("detached-head (no-base-ref)" if not base_ref else "detached-head")
        )
        return wt

    if not base_ref:
        wt.category = "unmerged"
        wt.removable = False
        wt.reason = "no-origin-base-ref"
        return wt

    merged = _is_ancestor(repo_path, wt.head, base_ref, git_exe=git_exe, env=env) if wt.head else None
    wt.merged_into_base = merged
    if merged is True:
        wt.category = "removable"
        wt.removable = True
        wt.merge_reason = "ancestor"
        wt.reason = f"ancestor-of-{base_ref},clean"
        return wt

    if wt.head and _is_squash_tree_noop(repo_path, base_ref, wt.head, base_tree_oid, git_exe=git_exe, env=env):
        wt.merged_into_base = True
        wt.category = "removable"
        wt.removable = True
        wt.merge_reason = "squash_tree_noop"
        wt.reason = "squash-tree-noop(git-cherry),clean"
        return wt

    wt.category = "unmerged"
    wt.reason = f"not-merged-into-{base_ref}" if merged is False else "merge-check-error"
    return wt


def _inspect_repo(
    repo_path: str | os.PathLike[str],
    *,
    active_paths: dict[str, str] | None = None,
    stale_days: float = DEFAULT_STALE_DAYS,
    allow_local_base: bool = False,
    workers: int = DEFAULT_WORKERS,
    active_check_unavailable: bool = False,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> RepoHygieneReport:
    repo_str = os.path.abspath(os.fspath(repo_path))
    active_map = active_paths or {}
    name = os.path.basename(os.path.normpath(repo_str))
    errors: list[str] = []

    default_branch, base_ref = detect_default_ref(
        repo_str,
        allow_local_base=allow_local_base,
        git_exe=git_exe,
        env=env,
    )
    primary = inspect_primary(
        repo_str,
        default_branch=default_branch,
        base_ref=base_ref,
        stale_days=stale_days,
        git_exe=git_exe,
        env=env,
    )
    base_tree_oid = _get_tree_oid(repo_str, base_ref, git_exe=git_exe, env=env) if base_ref else None

    wt_res = run_git(
        repo_str,
        ["worktree", "list", "--porcelain"],
        git_exe=git_exe,
        no_optional_locks=True,
        read_only=True,
        env=env,
    )
    if wt_res.returncode != 0:
        errors.append(f"git worktree list failed: {wt_res.stderr.strip() or wt_res.returncode}")
        entries: list[WorktreeEntry] = []
    else:
        entries = parse_worktree_porcelain(wt_res.stdout)

    primary_key = norm_path(repo_str)
    primary_marked = False
    for idx, wt in enumerate(entries):
        if norm_path(wt.path) == primary_key:
            wt.is_primary = True
            primary_marked = True
        elif idx == 0 and not primary_marked:
            wt.is_primary = True
            primary_marked = True

    all_wt_paths = [wt.path for wt in entries]

    def _classify(entry: WorktreeEntry) -> WorktreeEntry:
        try:
            _classify_entry(entry)
        except subprocess.TimeoutExpired as exc:
            entry.category = "protected"
            entry.removable = False
            entry.reason = str(exc)
            errors.append(f"{entry.path}: {exc}")
        else:
            if entry.reason == "status-error":
                errors.append(f"{entry.path}: git status failed or timed out")
        return entry

    def _classify_entry(entry: WorktreeEntry) -> None:
        classify_worktree(
            entry,
            repo_path=repo_str,
            default_branch=default_branch,
            base_ref=base_ref,
            active_paths=active_map,
            base_tree_oid=base_tree_oid,
            all_worktree_paths=all_wt_paths,
            git_exe=git_exe,
            env=env,
        )
        if entry.category == "removable":
            hazards = find_ignored_hazards(entry.path, git_exe=git_exe, env=env)
            if hazards:
                shown = ",".join(hazards[:3]) + (f",+{len(hazards) - 3}" if len(hazards) > 3 else "")
                entry.category = "protected"
                entry.removable = False
                entry.reason = f"{shown} ({entry.reason})"

    max_workers = max(1, min(workers, len(entries) or 1))
    if max_workers > 1 and len(entries) > 2:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            list(pool.map(_classify, entries))
    else:
        for wt in entries:
            _classify(wt)

    if active_check_unavailable:
        for wt in entries:
            if wt.category == "removable":
                wt.category = "protected"
                wt.removable = False
                wt.reason = f"active-session-check-unavailable ({wt.reason})"

    admin_entries = scan_admin_worktrees(repo_str, git_exe=git_exe, env=env)
    linked = [wt for wt in entries if not wt.is_primary]
    removable_count = sum(1 for wt in linked if wt.category == "removable")
    removable_by_reason = {
        reason: sum(1 for wt in linked if wt.category == "removable" and wt.merge_reason == reason)
        for reason in MERGE_REASONS
    }

    return RepoHygieneReport(
        name=name,
        path=repo_str,
        primary=primary,
        total_worktrees=len(entries),
        linked_worktrees=len(linked),
        prunable=sum(1 for wt in linked if wt.category == "prunable"),
        locked=sum(1 for wt in linked if wt.locked),
        removable=removable_count,
        protected=sum(1 for wt in linked if wt.category == "protected"),
        dirty=sum(1 for wt in linked if wt.category == "dirty"),
        detached=sum(1 for wt in linked if wt.category == "detached"),
        unmerged=sum(1 for wt in linked if wt.category == "unmerged"),
        agent_active=sum(1 for wt in linked if wt.agent_active),
        orphan_admin_entries=sum(1 for a in admin_entries if a.orphan and not a.locked),
        removable_by_reason=removable_by_reason,
        worktrees=entries,
        admin_entries=admin_entries,
        errors=errors,
    )


def inspect_repo(
    repo_path: str | os.PathLike[str],
    *,
    active_paths: dict[str, str] | None = None,
    stale_days: float = DEFAULT_STALE_DAYS,
    allow_local_base: bool = False,
    workers: int = DEFAULT_WORKERS,
    active_check_unavailable: bool = False,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> RepoHygieneReport:
    """Report on one repository without changing its files, index, refs or config."""
    try:
        return _inspect_repo(
            repo_path,
            active_paths=active_paths,
            stale_days=stale_days,
            allow_local_base=allow_local_base,
            workers=workers,
            active_check_unavailable=active_check_unavailable,
            git_exe=git_exe,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        path = os.path.abspath(os.fspath(repo_path))
        return RepoHygieneReport(
            name=os.path.basename(path),
            path=path,
            primary=PrimaryStatus(
                path=path, branch="UNKNOWN", default_branch=None, base_ref=None, head_date=None,
                base_date=None, behind=None, ahead=None, dirty_count=None, head_lag_days=None, is_stale=False,
            ),
            total_worktrees=0, linked_worktrees=0, prunable=0, locked=0, removable=0,
            protected=0, dirty=0, detached=0, unmerged=0, agent_active=0,
            errors=[str(exc)],
        )


def _list_prunable_ids(
    repo_path: str,
    *,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Ask Git which ``.git/worktrees`` entries a prune would delete, as ``{id: reason}``."""
    res = run_git(
        repo_path,
        ["worktree", "prune", "--dry-run", "--verbose"],
        git_exe=git_exe,
        read_only=True,
        env=env,
    )
    if res.returncode != 0:
        raise RuntimeError(f"worktree prune preview failed: {res.stderr.strip() or res.returncode}")
    found: dict[str, str] = {}
    # Git has printed this list on stdout in some versions and stderr in others.
    for line in (res.stdout + "\n" + res.stderr).splitlines():
        match = re.match(r"Removing worktrees/([^:]+): (.*)", line)
        if match:
            found[match.group(1)] = match.group(2)
    return found


def _find_unsaved_commit(
    repo_path: str,
    admin_path: Path,
    listed: WorktreeEntry | None,
    *,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> tuple[bool, str | None]:
    """Return ``(saved, commit)`` for the commit a worktree entry points to.

    ``saved`` is True only if a branch or tag reaches that commit, or if the
    entry is on a branch that has no commits yet.
    """

    def read(*parts: str) -> str:
        try:
            return admin_path.joinpath(*parts).read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return ""

    head = read("HEAD")
    commit: str | None = head if re.fullmatch(r"[0-9a-f]{40,64}", head) else None
    on_branch = head.startswith("ref: refs/heads/") and head != "ref: refs/heads/.invalid"
    if head == "ref: refs/heads/.invalid" and listed is not None:
        # The reftable format keeps the real HEAD elsewhere, so use Git's answer.
        commit = listed.head or None
    if on_branch:
        ref = head[len("ref: "):]
        res = run_git(
            repo_path, ["rev-parse", "--verify", "--quiet", ref], git_exe=git_exe, read_only=True, env=env
        )
        if res.returncode == 0:
            return True, None
        # The branch is gone. The last HEAD log line still names its commit.
        log = read("logs", "HEAD").splitlines()
        fields = log[-1].split(" ") if log else []
        commit = fields[1] if len(fields) > 1 else None
        if commit is None:
            return True, None
    if commit is None:
        return False, None
    res = run_git(
        repo_path,
        ["for-each-ref", "--count=1", "--contains", commit, "refs/heads", "refs/tags", "refs/remotes"],
        git_exe=git_exe,
        read_only=True,
        env=env,
    )
    return (res.returncode == 0 and bool(res.stdout.strip())), commit


def _prune_metadata(
    report: RepoHygieneReport,
    *,
    dry_run: bool,
    prune_unreachable: bool,
    errors: list[str],
    git_exe: str | None,
    env: dict[str, str] | None,
) -> list[PruneAction]:
    """Plan or run ``git worktree prune``, keeping entries that hold an unsaved commit."""
    reasons = _list_prunable_ids(report.path, git_exe=git_exe, env=env)
    common_dir = resolve_git_common_dir(report.path, git_exe=git_exe, env=env)
    if not reasons:
        return []
    if common_dir is None:
        raise RuntimeError("could not find the .git directory")
    targets = {a.name: str(Path(a.gitdir_target).parent) for a in report.admin_entries if a.gitdir_target}
    listed = {norm_path(wt.path): wt for wt in report.worktrees}

    actions: list[PruneAction] = []
    admin_paths: dict[int, Path] = {}
    for name, reason in reasons.items():
        admin_path = common_dir / "worktrees" / name
        target = targets.get(name, str(admin_path))
        action = PruneAction(kind="prune_metadata", target=target, reason=reason)
        saved, commit = _find_unsaved_commit(
            report.path, admin_path, listed.get(norm_path(target)), git_exe=git_exe, env=env
        )
        if not saved:
            action.commit = commit
            if commit:
                action.detail = (
                    f"commit {commit} is not on any branch or tag; "
                    f"save it with: git branch <name> {commit}"
                )
            else:
                action.detail = "could not read which commit this entry points to"
            if not prune_unreachable:
                action.status = "refused"
                action.detail += "; or pass --prune-unreachable"
        admin_paths[id(action)] = admin_path
        actions.append(action)

    approved = [a for a in actions if a.status != "refused"]
    if dry_run or not approved:
        return actions

    # "git worktree prune" has no way to name entries, but it skips locked ones.
    # If this process dies here, a refused entry stays locked, which keeps it.
    locks: list[Path] = []
    failure = ""
    try:
        for action in actions:
            if action.status == "refused":
                lock = admin_paths[id(action)] / "locked"
                with lock.open("x", encoding="utf-8") as fh:
                    fh.write("git-worktree-accel: holds a commit that may not be saved elsewhere")
                locks.append(lock)
        res = run_git(report.path, ["worktree", "prune"], git_exe=git_exe, env=env)
        if res.returncode != 0:
            failure = res.stderr.strip() or f"exit {res.returncode}"
    except (OSError, subprocess.TimeoutExpired) as exc:
        failure = str(exc)
    finally:
        for lock in locks:
            try:
                lock.unlink()
            except OSError as exc:
                errors.append(f"could not unlock {lock.parent}: {exc}")

    for action in approved:
        action.executed = True
        if admin_paths[id(action)].exists():
            action.status = "error"
            action.detail = failure or "Git kept this entry"
            errors.append(f"worktree prune failed for {action.target}: {action.detail}")
        else:
            action.status = "done"
    return actions


def _is_listed(
    repo_path: str, worktree_path: str, *, git_exe: str | None, env: dict[str, str] | None
) -> bool:
    """Return True if Git still has an entry for worktree_path, or cannot say."""
    try:
        res = run_git(repo_path, ["worktree", "list", "--porcelain"], git_exe=git_exe, read_only=True, env=env)
    except subprocess.TimeoutExpired:
        return True
    key = norm_path(worktree_path)
    return res.returncode != 0 or any(norm_path(e.path) == key for e in parse_worktree_porcelain(res.stdout))


def _remove_worktree(
    report: RepoHygieneReport,
    wt: WorktreeEntry,
    action: PruneAction,
    lost: list[str],
    *,
    git_exe: str | None,
    env: dict[str, str] | None,
) -> None:
    """Run ``git worktree remove``, then check the disk instead of trusting the exit status."""
    action.executed = True
    problem = ""
    try:
        res = run_git(report.path, ["worktree", "remove", wt.path], git_exe=git_exe, env=env)
        if res.returncode != 0:
            problem = res.stderr.strip() or f"exit {res.returncode}"
    except (OSError, subprocess.TimeoutExpired) as exc:
        problem = str(exc)

    if not os.path.lexists(wt.path):
        if not problem or not _is_listed(report.path, wt.path, git_exe=git_exe, env=env):
            action.status = "done"
            return
        action.status = "incomplete"
        action.detail = f"{problem}; the folder is gone, and prune-orphans --apply clears a leftover Git entry"
        return

    intact = (
        bool(problem)
        and os.path.lexists(os.path.join(wt.path, ".git"))
        and get_dirty_count(wt.path, git_exe=git_exe, env=env) == 0
        and list_untracked_files(wt.path, git_exe=git_exe, env=env) == lost
    )
    if intact:
        action.status = "error"
        action.detail = f"{problem}; nothing was deleted"
        return
    action.status = "incomplete"
    saved = f"branch {wt.branch}" if wt.branch else f"commit {wt.head}"
    action.detail = (
        f"{problem or 'Git reported success but left the folder'}; "
        f"{_count_remaining_files(wt.path)} file(s) remain in the folder. "
        f"Committed work is still on {saved}. Check the folder, then delete it by hand"
    )


def prune_orphans(
    repo_path: str | os.PathLike[str],
    *,
    apply: bool = False,
    remove_merged: bool = False,
    include_ignored: bool = False,
    prune_unreachable: bool = False,
    allow_local_base: bool = False,
    active_paths: dict[str, str] | None = None,
    active_check_unavailable: bool = False,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> RepoPruneReport:
    """Safely plan or execute worktree orphan pruning (dry-run by default).

    - Never touches locked worktrees, active branches, dirty trees, or unmerged worktrees.
    - When ``apply=False`` (default), performs zero mutations.
    - When ``apply=True``, runs ``git worktree prune`` for missing/prunable entries.
      An entry whose commit no branch or tag reaches is refused unless
      ``prune_unreachable=True``.
    - Only when both ``apply=True`` and ``remove_merged=True`` are set does it
      remove verified clean merged worktrees via ``git worktree remove`` (never ``--force``).
    - A merged worktree holding untracked or gitignored files is refused unless
      ``include_ignored=True``. Dry runs report the same refusal and file list.
    """
    dry_run = not apply
    report = inspect_repo(
        repo_path,
        active_paths=active_paths,
        allow_local_base=allow_local_base,
        active_check_unavailable=active_check_unavailable,
        git_exe=git_exe,
        env=env,
    )

    actions: list[PruneAction] = []
    protected_locked: list[str] = []
    skipped_active_or_dirty: list[str] = []
    errors = list(report.errors)

    for wt in report.worktrees:
        if wt.is_primary:
            continue
        if wt.locked:
            protected_locked.append(wt.path)
        elif wt.category in ("dirty", "unmerged", "detached", "protected"):
            skipped_active_or_dirty.append(f"{wt.path} ({wt.category}: {wt.reason})")

    if not report.errors or report.worktrees:
        try:
            actions.extend(
                _prune_metadata(
                    report,
                    dry_run=dry_run,
                    prune_unreachable=prune_unreachable,
                    errors=errors,
                    git_exe=git_exe,
                    env=env,
                )
            )
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            errors.append(f"metadata was not pruned: {exc}")

    if remove_merged:
        for wt in report.worktrees:
            if wt.is_primary or wt.category != "removable" or wt.locked:
                continue
            action = PruneAction(
                kind="remove_worktree",
                target=wt.path,
                reason=wt.reason,
            )
            lost = list_untracked_files(wt.path, git_exe=git_exe, env=env)
            try:
                junction = _find_junction(wt.path)
                scan_error = ""
            except OSError as exc:
                junction, scan_error = None, str(exc)
            if lost is None:
                action.status = "refused"
                action.detail = "could not list untracked and ignored files"
            elif junction or scan_error:
                action.status = "refused"
                action.detail = (
                    f"{junction} is a junction, which Git would leave behind"
                    if junction
                    else f"could not check for junctions: {scan_error}"
                )
            else:
                action.lost_file_count = len(lost)
                action.lost_files = lost[:LOST_FILES_SHOWN]
                if lost and not include_ignored:
                    action.status = "refused"
                    action.detail = "pass --include-ignored to delete these files with the worktree"
            if not dry_run and action.status != "refused":
                # Re-verify cleanliness right before non-forced removal.
                dirty_now = get_dirty_count(wt.path, git_exe=git_exe, env=env)
                hidden_now = count_hidden_files(wt.path, git_exe=git_exe, env=env)
                if dirty_now != 0 or hidden_now != 0:
                    action.status = "skipped"
                    action.detail = "worktree became dirty or unreadable before removal"
                    skipped_active_or_dirty.append(f"{wt.path} (recheck-dirty)")
                else:
                    _remove_worktree(report, wt, action, lost or [], git_exe=git_exe, env=env)
                    if action.status != "done":
                        errors.append(f"worktree remove failed for {wt.path}: {action.detail}")
            actions.append(action)

    return RepoPruneReport(
        repo=report.path,
        dry_run=dry_run,
        remove_merged=remove_merged,
        actions=actions,
        protected_locked=protected_locked,
        skipped_active_or_dirty=skipped_active_or_dirty,
        errors=errors,
    )


def format_doctor_text(reports: Sequence[RepoHygieneReport], *, verbose: bool = False) -> str:
    lines: list[str] = [
        "Git Worktree Doctor (read-only)",
        "",
    ]
    for r in reports:
        primary_state = "STALE: " + "; ".join(r.primary.stale_reasons) if r.primary.is_stale else "fresh"
        pdirty = "?" if r.primary.dirty_count is None else str(r.primary.dirty_count)
        lines.append(f"Repository: {r.name} ({r.path})")
        lines.append(
            f"  Primary: branch={r.primary.branch} status={primary_state} dirty={pdirty}"
        )
        lines.append(
            f"  Worktrees: total={r.total_worktrees} linked={r.linked_worktrees} "
            f"prunable={r.prunable} locked={r.locked} removable={r.removable} "
            f"dirty={r.dirty} unmerged={r.unmerged} detached={r.detached} protected={r.protected}"
        )
        if r.orphan_admin_entries:
            lines.append(f"  Orphan .git/worktrees entries: {r.orphan_admin_entries}")
        if verbose or r.linked_worktrees > 0:
            for wt in r.worktrees:
                if wt.is_primary and not verbose:
                    continue
                br = wt.branch or "(detached)"
                lines.append(
                    f"    [{wt.category:<9}] ({wt.agent_hint}) {wt.path} | branch={br} | {wt.reason}"
                )
        for err in r.errors:
            lines.append(f"  Error: {err}")
        lines.append("")
    return "\n".join(lines).rstrip()


def _display_path(path: str) -> str:
    """Escape names that could break the terminal layout or a legacy console encoding."""
    return path if path.isascii() and path.isprintable() else ascii(path)[1:-1]


def format_prune_text(reports: Sequence[RepoPruneReport]) -> str:
    lines: list[str] = []
    for rep in reports:
        mode = "DRY-RUN (no changes made; pass --apply to execute)" if rep.dry_run else "APPLIED"
        lines.append(f"Repository: {rep.repo} [{mode}]")
        if not rep.actions:
            lines.append("  No orphan metadata or eligible worktrees to prune.")
        else:
            for act in rep.actions:
                detail = f" ({act.detail})" if act.detail else ""
                lines.append(f"  [{act.status}] {act.kind}: {act.target} -- {act.reason}{detail}")
                if act.lost_file_count:
                    verb = "were deleted" if act.status == "done" else "would be lost"
                    lines.append(f"    {act.lost_file_count} untracked or ignored file(s) {verb}:")
                    lines.extend(f"      {_display_path(path)}" for path in act.lost_files)
                    hidden = act.lost_file_count - len(act.lost_files)
                    if hidden:
                        lines.append(f"      ... and {hidden} more")
        if rep.protected_locked:
            lines.append(f"  Locked (untouched): {len(rep.protected_locked)}")
        if rep.skipped_active_or_dirty:
            lines.append(f"  Active/dirty/unmerged (untouched): {len(rep.skipped_active_or_dirty)}")
        for err in rep.errors:
            lines.append(f"  Error: {err}")
    return "\n".join(lines)
