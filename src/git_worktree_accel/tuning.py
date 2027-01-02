"""Report Git settings that affect speed on Windows, and print the commands to change them."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Iterable, Sequence

from .git_ops import GitError, resolve_git_common_dir, run_git
from .shell import git_command


@dataclass(frozen=True)
class TuningSetting:
    key: str
    recommended: str
    description: str
    optional_fsmonitor: bool = False


TUNING_PROFILE: tuple[TuningSetting, ...] = (
    TuningSetting(
        key="core.fscache",
        recommended="true",
        description="Cache NTFS stat() calls across directory walks",
    ),
    TuningSetting(
        key="core.preloadIndex",
        recommended="true",
        description="Parallelize index stat refresh across worker threads",
    ),
    TuningSetting(
        key="core.untrackedCache",
        recommended="true",
        description="Cache directory mtimes to accelerate untracked file scans",
    ),
    TuningSetting(
        key="core.fsmonitor",
        recommended="true",
        description="Enable Git built-in filesystem monitor daemon to avoid full-tree scans",
        optional_fsmonitor=True,
    ),
    TuningSetting(
        key="feature.manyFiles",
        recommended="true",
        description="Enable index v4 and large-working-tree optimizations",
    ),
    TuningSetting(
        key="index.threads",
        recommended="true",
        description="Auto-scale multi-threaded index loading and verification",
    ),
    TuningSetting(
        key="gc.auto",
        recommended="0",
        description="Disable surprise blocking auto-gc during parallel worktree runs",
    ),
    TuningSetting(
        key="gc.writeCommitGraph",
        recommended="true",
        description="Keep commit-graph updated for fast merge-base and log queries",
    ),
    TuningSetting(
        key="fetch.writeCommitGraph",
        recommended="true",
        description="Refresh commit-graph automatically on fetch",
    ),
    TuningSetting(
        key="maintenance.auto",
        recommended="true",
        description="Enable lightweight non-blocking background maintenance",
    ),
    TuningSetting(
        key="maintenance.gc.enabled",
        recommended="false",
        description="Prevent maintenance from running full pruning gc automatically",
    ),
    TuningSetting(
        key="maintenance.loose-objects.enabled",
        recommended="false",
        description="Avoid pruning loose objects while parallel worktrees are active",
    ),
    TuningSetting(
        key="maintenance.commit-graph.enabled",
        recommended="true",
        description="Incrementally update commit-graph metadata during maintenance",
    ),
    TuningSetting(
        key="maintenance.incremental-repack.enabled",
        recommended="true",
        description="Incrementally repack objects without pruning live worktree refs",
    ),
)

DEFAULT_DEFENDER_PROCESSES: tuple[str, ...] = (
    "git.exe",
    "git-remote-https.exe",
    "ssh.exe",
)


@dataclass
class SettingAudit:
    key: str
    recommended: str
    effective_value: str | None
    compliant: bool
    description: str


@dataclass
class RepoAuditReport:
    repo: str
    status: str  # "tuned" | "needs_tuning" | "error"
    settings: list[SettingAudit] = field(default_factory=list)
    commit_graph_exists: bool = False
    pack_count: int = 0
    multi_pack_index_exists: bool = False
    commands: list[str] = field(default_factory=list)
    error: str | None = None


@dataclass
class DefenderPreview:
    print_only: bool
    elevated_required: bool
    paths: list[str]
    processes: list[str]
    commands: list[str]
    note: str


def _normalize(value: str | None) -> str | None:
    if value is None:
        return None
    lowered = value.strip().lower()
    return {"yes": "true", "on": "true", "": "true", "no": "false", "off": "false"}.get(lowered, lowered)


def _inspect_object_indexes(common_dir: Path) -> tuple[bool, int, bool]:
    info = common_dir / "objects" / "info"
    pack_dir = common_dir / "objects" / "pack"
    has_graph = (info / "commit-graph").is_file() or (info / "commit-graphs" / "commit-graph-chain").is_file()
    packs = sum(1 for _ in pack_dir.glob("*.pack"))
    return has_graph, packs, (pack_dir / "multi-pack-index").is_file()


def audit_repo(repo_path: str | os.PathLike[str], *, include_fsmonitor: bool = True) -> RepoAuditReport:
    """Compare a repository's settings with the recommended ones. Changes nothing."""
    repo = os.path.abspath(os.fspath(repo_path))
    settings: list[SettingAudit] = []
    try:
        common_dir = resolve_git_common_dir(repo)
        for item in TUNING_PROFILE:
            if item.optional_fsmonitor and not include_fsmonitor:
                continue
            res = run_git(repo, ["config", "--null", "--get", item.key], ok=(0, 1))
            value = res.stdout.split("\0")[0] if res.returncode == 0 else None
            settings.append(
                SettingAudit(item.key, item.recommended, value, _normalize(value) == item.recommended, item.description)
            )
        has_graph, packs, has_midx = _inspect_object_indexes(common_dir)
    except (GitError, OSError) as exc:
        return RepoAuditReport(repo=repo, status="error", error=str(exc))

    commands = [
        git_command(repo, ["config", "--local", s.key, s.recommended]) for s in settings if not s.compliant
    ]
    if not has_graph:
        commands.append(git_command(repo, ["commit-graph", "write", "--reachable", "--changed-paths"]))
    if packs and not has_midx:
        commands.append(git_command(repo, ["multi-pack-index", "write"]))
    return RepoAuditReport(
        repo=repo,
        status="needs_tuning" if commands else "tuned",
        settings=settings,
        commit_graph_exists=has_graph,
        pack_count=packs,
        multi_pack_index_exists=has_midx,
        commands=commands,
    )


def _ps_single_quote(value: str) -> str:
    """Safely wrap a string in a PowerShell single-quoted literal."""
    return "'" + value.replace("'", "''") + "'"


def build_defender_commands(
    paths: Iterable[str | os.PathLike[str]],
    *,
    include_git_processes: bool = True,
) -> DefenderPreview:
    """Generate print-only Windows Defender exclusion commands.

    Never executes Add-MpPreference, never requests elevation, and never alters
    Windows Defender settings automatically.
    """
    unique_paths: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        if not raw:
            continue
        abs_path = os.path.normpath(os.path.abspath(os.fspath(raw)))
        key = os.path.normcase(abs_path)
        if key not in seen:
            seen.add(key)
            unique_paths.append(abs_path)

    processes = list(DEFAULT_DEFENDER_PROCESSES) if include_git_processes else []
    commands: list[str] = []
    for path in unique_paths:
        commands.append(f"Add-MpPreference -ExclusionPath {_ps_single_quote(path)}")
    for proc in processes:
        commands.append(f"Add-MpPreference -ExclusionProcess {_ps_single_quote(proc)}")

    return DefenderPreview(
        print_only=True,
        elevated_required=True,
        paths=unique_paths,
        processes=processes,
        commands=commands,
        note=(
            "Print-only preview. Review carefully and run only trusted local paths "
            "in an elevated PowerShell prompt if you want to reduce Defender real-time "
            "scan overhead on Git worktrees."
        ),
    )


def format_audit_text(reports: Sequence[RepoAuditReport], defender: DefenderPreview | None = None) -> str:
    lines = ["Git settings report (nothing was changed)"]
    for rep in reports:
        lines += ["", f"Repository: {rep.repo}"]
        if rep.error:
            lines.append(f"  Error: {rep.error}")
            continue
        matched = sum(s.compliant for s in rep.settings)
        lines.append(f"  {matched} of {len(rep.settings)} settings match")
        for item in rep.settings:
            marker = "[OK]   " if item.compliant else "[DRIFT]"
            actual = "<unset>" if item.effective_value is None else item.effective_value
            lines.append(f"    {marker} {item.key} = {actual} (recommended: {item.recommended})")
        if rep.commands:
            lines.append("  To change them yourself:")
            lines += [f"    {cmd}" for cmd in rep.commands]
    if defender is not None:
        lines += ["", "Windows Defender exclusions (printed only):", f"  Note: {defender.note}"]
        lines += [f"  {cmd}" for cmd in defender.commands]
    return "\n".join(lines)
