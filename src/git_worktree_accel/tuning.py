"""Audit and apply safe Windows NTFS Git tuning and print-only Defender previews."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import subprocess
from typing import Iterable, Sequence

from .git_ops import resolve_git_common_dir, run_git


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
    local_value: str | None
    compliant: bool
    description: str


@dataclass
class RepoAuditReport:
    repo: str
    status: str  # "tuned" | "needs_tuning" | "skipped_absent" | "error"
    git_common_dir: str | None = None
    matched_count: int = 0
    total_settings: int = 0
    settings: list[SettingAudit] = field(default_factory=list)
    commit_graph_exists: bool = False
    pack_count: int = 0
    multi_pack_index_exists: bool = False
    error: str | None = None


@dataclass
class RepoApplyReport:
    repo: str
    status: str  # "ok" | "dry_run" | "skipped_absent" | "error"
    dry_run: bool = False
    changes: dict[str, dict[str, str | None]] = field(default_factory=dict)
    config: dict[str, str | None] = field(default_factory=dict)
    commit_graph_action: str = "skipped"
    commit_graph_exists: bool = False
    pack_count: int = 0
    multi_pack_index_action: str = "skipped"
    multi_pack_index_exists: bool = False
    errors: list[str] = field(default_factory=list)


@dataclass
class DefenderPreview:
    print_only: bool
    elevated_required: bool
    paths: list[str]
    processes: list[str]
    commands: list[str]
    note: str


def active_profile(*, include_fsmonitor: bool = True) -> tuple[TuningSetting, ...]:
    """Return the active tuning settings tuple."""
    if include_fsmonitor:
        return TUNING_PROFILE
    return tuple(s for s in TUNING_PROFILE if not s.optional_fsmonitor)


def _normalize_git_value(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip().lower()
    if cleaned in ("yes", "on"):
        return "true"
    if cleaned in ("no", "off"):
        return "false"
    return cleaned


def _values_match(actual: str | None, recommended: str) -> bool:
    norm_actual = _normalize_git_value(actual)
    norm_rec = _normalize_git_value(recommended)
    if norm_actual is None or norm_rec is None:
        return False
    if norm_actual == norm_rec:
        return True
    # index.threads=0 and index.threads=true both auto-detect CPU count in Git.
    if norm_rec == "true" and norm_actual == "0":
        return False
    return False


def _read_config_value(
    repo_path: str | os.PathLike[str],
    key: str,
    *,
    local_only: bool = False,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> str | None:
    args = ["config"]
    if local_only:
        args.append("--local")
    args.extend(["--get", key])
    res = run_git(
        repo_path,
        args,
        git_exe=git_exe,
        no_optional_locks=True,
        read_only=True,
        env=env,
    )
    if res.returncode != 0:
        return None
    return res.stdout.strip()


def _inspect_object_indexes(git_common_dir: Path) -> tuple[bool, int, bool]:
    cg_single = (git_common_dir / "objects" / "info" / "commit-graph").is_file()
    cg_chain = (git_common_dir / "objects" / "info" / "commit-graphs" / "commit-graph-chain").is_file()
    pack_dir = git_common_dir / "objects" / "pack"
    pack_count = 0
    if pack_dir.is_dir():
        pack_count = sum(1 for entry in pack_dir.iterdir() if entry.is_file() and entry.suffix == ".pack")
    midx_exists = (pack_dir / "multi-pack-index").is_file()
    return (cg_single or cg_chain), pack_count, midx_exists


def _audit_repo(
    repo_path: str | os.PathLike[str],
    *,
    include_fsmonitor: bool = True,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> RepoAuditReport:
    """Inspect a repository's NTFS Git tuning settings without modifying anything."""
    repo_str = os.path.abspath(os.fspath(repo_path))
    if not os.path.exists(repo_str):
        return RepoAuditReport(repo=repo_str, status="skipped_absent")

    common_dir = resolve_git_common_dir(repo_str, git_exe=git_exe, env=env)
    if common_dir is None:
        return RepoAuditReport(
            repo=repo_str,
            status="error",
            error="not_a_git_repository",
        )

    profile = active_profile(include_fsmonitor=include_fsmonitor)
    audits: list[SettingAudit] = []
    matched = 0
    for setting in profile:
        effective = _read_config_value(repo_str, setting.key, local_only=False, git_exe=git_exe, env=env)
        local_val = _read_config_value(repo_str, setting.key, local_only=True, git_exe=git_exe, env=env)
        ok = _values_match(effective, setting.recommended)
        if ok:
            matched += 1
        audits.append(
            SettingAudit(
                key=setting.key,
                recommended=setting.recommended,
                effective_value=effective,
                local_value=local_val,
                compliant=ok,
                description=setting.description,
            )
        )

    cg_exists, pack_count, midx_exists = _inspect_object_indexes(common_dir)
    needs_midx = pack_count > 0 and not midx_exists
    status = "tuned" if (matched == len(profile) and not needs_midx) else "needs_tuning"

    return RepoAuditReport(
        repo=repo_str,
        status=status,
        git_common_dir=str(common_dir),
        matched_count=matched,
        total_settings=len(profile),
        settings=audits,
        commit_graph_exists=cg_exists,
        pack_count=pack_count,
        multi_pack_index_exists=midx_exists,
    )


def audit_repo(
    repo_path: str | os.PathLike[str],
    *,
    include_fsmonitor: bool = True,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> RepoAuditReport:
    """Inspect a repository's NTFS Git tuning settings without modifying anything."""
    try:
        return _audit_repo(repo_path, include_fsmonitor=include_fsmonitor, git_exe=git_exe, env=env)
    except subprocess.TimeoutExpired as exc:
        return RepoAuditReport(repo=os.path.abspath(os.fspath(repo_path)), status="error", error=str(exc))


def _apply_repo(
    repo_path: str | os.PathLike[str],
    *,
    dry_run: bool = False,
    include_fsmonitor: bool = True,
    write_commit_graph: bool = True,
    write_midx: bool = True,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
    changes: dict[str, dict[str, str | None]],
) -> RepoApplyReport:
    repo_str = os.path.abspath(os.fspath(repo_path))
    if not os.path.exists(repo_str):
        return RepoApplyReport(repo=repo_str, status="skipped_absent", dry_run=dry_run)

    common_dir = resolve_git_common_dir(repo_str, git_exe=git_exe, env=env)
    if common_dir is None:
        return RepoApplyReport(
            repo=repo_str,
            status="error",
            dry_run=dry_run,
            errors=["not_a_git_repository"],
        )

    profile = active_profile(include_fsmonitor=include_fsmonitor)
    readback: dict[str, str | None] = {}
    errors: list[str] = []

    for setting in profile:
        current_local = _read_config_value(repo_str, setting.key, local_only=True, git_exe=git_exe, env=env)
        if not _values_match(current_local, setting.recommended):
            changes[setting.key] = {"before": current_local, "after": setting.recommended}
            if not dry_run:
                res = run_git(
                    repo_str,
                    ["config", "--local", setting.key, setting.recommended],
                    git_exe=git_exe,
                    env=env,
                )
                if res.returncode != 0:
                    errors.append(f"config_set_failed:{setting.key}:{res.stderr.strip() or res.stdout.strip()}")

        if dry_run:
            readback[setting.key] = setting.recommended
        else:
            val = _read_config_value(repo_str, setting.key, local_only=True, git_exe=git_exe, env=env)
            readback[setting.key] = val
            if val is None:
                errors.append(f"config_readback_missing:{setting.key}")

    cg_action = "skipped_disabled"
    if write_commit_graph:
        rev = run_git(
            repo_str,
            ["rev-list", "--all", "--max-count=1"],
            git_exe=git_exe,
            no_optional_locks=True,
            read_only=True,
            env=env,
        )
        if rev.returncode == 0 and rev.stdout.strip():
            if dry_run:
                cg_action = "would_write"
            else:
                cg_res = run_git(
                    repo_str,
                    ["commit-graph", "write", "--reachable", "--changed-paths"],
                    git_exe=git_exe,
                    env=env,
                )
                if cg_res.returncode == 0:
                    cg_action = "written"
                else:
                    cg_action = "error"
                    errors.append(f"commit_graph_failed:{cg_res.stderr.strip() or cg_res.stdout.strip()}")
        else:
            cg_action = "skipped_no_commits"

    _, pack_count, _ = _inspect_object_indexes(common_dir)
    midx_action = "skipped_disabled"
    if write_midx:
        if pack_count > 0:
            if dry_run:
                midx_action = "would_write"
            else:
                midx_res = run_git(
                    repo_str,
                    ["multi-pack-index", "write"],
                    git_exe=git_exe,
                    env=env,
                )
                if midx_res.returncode == 0:
                    midx_action = "written"
                else:
                    midx_action = "error"
                    errors.append(f"multi_pack_index_failed:{midx_res.stderr.strip() or midx_res.stdout.strip()}")
        else:
            midx_action = "skipped_no_packs"

    cg_exists, pack_count_after, midx_exists = _inspect_object_indexes(common_dir)
    if errors:
        status = "error"
    elif dry_run:
        status = "dry_run"
    else:
        status = "ok"

    return RepoApplyReport(
        repo=repo_str,
        status=status,
        dry_run=dry_run,
        changes=changes,
        config=readback,
        commit_graph_action=cg_action,
        commit_graph_exists=cg_exists,
        pack_count=pack_count_after,
        multi_pack_index_action=midx_action,
        multi_pack_index_exists=midx_exists,
        errors=errors,
    )


def apply_repo(
    repo_path: str | os.PathLike[str],
    *,
    dry_run: bool = False,
    include_fsmonitor: bool = True,
    write_commit_graph: bool = True,
    write_midx: bool = True,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> RepoApplyReport:
    """Apply safe, repo-local NTFS Git tuning without touching working-tree files."""
    changes: dict[str, dict[str, str | None]] = {}
    try:
        return _apply_repo(
            repo_path,
            dry_run=dry_run,
            include_fsmonitor=include_fsmonitor,
            write_commit_graph=write_commit_graph,
            write_midx=write_midx,
            git_exe=git_exe,
            env=env,
            changes=changes,
        )
    except subprocess.TimeoutExpired as exc:
        return RepoApplyReport(
            repo=os.path.abspath(os.fspath(repo_path)),
            status="error",
            dry_run=dry_run,
            changes=changes,
            errors=[f"{exc}; stopped part way, so run apply again"],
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


def format_audit_text(
    reports: Sequence[RepoAuditReport],
    defender: DefenderPreview | None = None,
) -> str:
    lines: list[str] = []
    for rep in reports:
        lines.append(f"Repository: {rep.repo}")
        lines.append(f"  Status: {rep.status} ({rep.matched_count}/{rep.total_settings} settings compliant)")
        if rep.error:
            lines.append(f"  Error: {rep.error}")
            continue
        if rep.status == "skipped_absent":
            continue
        lines.append(
            f"  Indexes: commit-graph={'yes' if rep.commit_graph_exists else 'no'}, "
            f"packs={rep.pack_count}, multi-pack-index={'yes' if rep.multi_pack_index_exists else 'no'}"
        )
        for item in rep.settings:
            marker = "[OK]  " if item.compliant else "[DRIFT]"
            actual = item.effective_value if item.effective_value is not None else "<unset>"
            lines.append(f"    {marker} {item.key} = {actual} (recommended: {item.recommended})")
    if defender is not None:
        lines.append("")
        lines.append("Windows Defender Exclusion Preview (print-only, not executed):")
        lines.append(f"  Note: {defender.note}")
        for cmd in defender.commands:
            lines.append(f"  {cmd}")
    return "\n".join(lines)


def format_apply_text(
    reports: Sequence[RepoApplyReport],
    defender: DefenderPreview | None = None,
) -> str:
    lines: list[str] = []
    for rep in reports:
        mode = " [dry-run]" if rep.dry_run else ""
        lines.append(f"Repository: {rep.repo}{mode}")
        lines.append(f"  Status: {rep.status} ({len(rep.changes)} setting(s) updated)")
        for key, diff in rep.changes.items():
            before = diff["before"] if diff["before"] is not None else "<unset>"
            lines.append(f"    * {key}: {before} -> {diff['after']}")
        if rep.status not in ("skipped_absent",):
            lines.append(
                f"  Indexes: commit-graph={rep.commit_graph_action} "
                f"(exists={'yes' if rep.commit_graph_exists else 'no'}), "
                f"multi-pack-index={rep.multi_pack_index_action} "
                f"(packs={rep.pack_count}, exists={'yes' if rep.multi_pack_index_exists else 'no'})"
            )
        for err in rep.errors:
            lines.append(f"  Error: {err}")
    if defender is not None:
        lines.append("")
        lines.append("Windows Defender Exclusion Preview (print-only, not executed):")
        lines.append(f"  Note: {defender.note}")
        for cmd in defender.commands:
            lines.append(f"  {cmd}")
    return "\n".join(lines)
