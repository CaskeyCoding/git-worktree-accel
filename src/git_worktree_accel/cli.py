"""Command-line interface for git-worktree-accel."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import os
import subprocess
import sys
from typing import Sequence

from . import __version__
from .bench import (
    format_repo_bench_text,
    format_synthetic_bench_text,
    run_repo_benchmark,
    run_synthetic_benchmark,
)
from .git_ops import DEFAULT_READ_TIMEOUT, DEFAULT_WRITE_TIMEOUT, discover_repos, resolve_repo_toplevel, set_git_timeout
from .hygiene import (
    DEFAULT_STALE_DAYS,
    DEFAULT_WORKERS,
    format_doctor_text,
    format_prune_text,
    inspect_repo,
    load_orca_active_paths,
    prune_orphans,
)
from .tuning import (
    apply_repo,
    audit_repo,
    build_defender_commands,
    format_apply_text,
    format_audit_text,
)


def _toplevel_or_none(path: str) -> object | None:
    try:
        return resolve_repo_toplevel(path)
    except subprocess.TimeoutExpired:
        return None  # The command itself then reports the timeout for this path.


def _resolve_target_repos(
    paths: Sequence[str],
    *,
    roots: Sequence[str] = (),
) -> list[str]:
    """Resolve explicit positional repo paths or scanned roots (defaults to CWD)."""
    if paths or roots:
        resolved: list[str] = []
        seen: set[str] = set()
        for raw in paths:
            expanded = os.path.abspath(os.path.expanduser(raw))
            top = _toplevel_or_none(expanded) if os.path.isdir(expanded) else None
            target = str(top) if top is not None else expanded
            key = os.path.normcase(os.path.normpath(target))
            if key not in seen:
                seen.add(key)
                resolved.append(target)
        for repo in discover_repos(roots=roots):
            key = os.path.normcase(os.path.normpath(repo))
            if key not in seen:
                seen.add(key)
                resolved.append(repo)
        return resolved

    cwd = os.getcwd()
    top = _toplevel_or_none(cwd)
    return [str(top) if top is not None else cwd]


def _emit_json(payload: dict) -> None:
    print(json.dumps(payload, indent=2))


def _cmd_audit(args: argparse.Namespace) -> int:
    repos = _resolve_target_repos(args.paths, roots=args.root or ())
    include_fsmonitor = not args.no_fsmonitor
    reports = [audit_repo(repo, include_fsmonitor=include_fsmonitor) for repo in repos]
    defender = (
        build_defender_commands(repos, include_git_processes=not args.no_process_exclusions)
        if args.defender_commands
        else None
    )

    if args.json:
        _emit_json({
            "schema": "git-worktree-accel.audit.v1",
            "repos": [asdict(r) for r in reports],
            "defender_preview": asdict(defender) if defender is not None else None,
        })
    else:
        print(format_audit_text(reports, defender=defender))

    return 1 if any(r.status == "error" for r in reports) else 0


def _cmd_apply(args: argparse.Namespace) -> int:
    repos = _resolve_target_repos(args.paths, roots=args.root or ())
    include_fsmonitor = not args.no_fsmonitor
    reports = [
        apply_repo(
            repo,
            dry_run=args.dry_run,
            include_fsmonitor=include_fsmonitor,
            write_commit_graph=not args.skip_commit_graph,
            write_midx=not args.skip_midx,
        )
        for repo in repos
    ]
    defender = (
        build_defender_commands(repos, include_git_processes=not args.no_process_exclusions)
        if args.defender_commands
        else None
    )

    if args.json:
        _emit_json({
            "schema": "git-worktree-accel.apply.v1",
            "dry_run": bool(args.dry_run),
            "repos": [asdict(r) for r in reports],
            "defender_preview": asdict(defender) if defender is not None else None,
        })
    else:
        print(format_apply_text(reports, defender=defender))

    return 1 if any(r.status == "error" for r in reports) else 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    repos = _resolve_target_repos(args.paths, roots=args.root or ())
    active_paths: dict[str, str] = {}
    active_note = "not-checked"
    active_unavailable = False
    if args.check_orca:
        active_paths, active_note = load_orca_active_paths()
        active_unavailable = not active_note.startswith("available")

    reports = [
        inspect_repo(
            repo,
            active_paths=active_paths,
            stale_days=args.stale_days,
            allow_local_base=args.allow_local_base,
            workers=args.workers,
            active_check_unavailable=active_unavailable,
        )
        for repo in repos
    ]

    if args.json:
        _emit_json({
            "schema": "git-worktree-accel.doctor.v1",
            "read_only": True,
            "active_session_check": active_note,
            "repo_count": len(reports),
            "repos": [asdict(r) for r in reports],
        })
    else:
        print(format_doctor_text(reports, verbose=args.verbose))

    return 1 if any(r.errors for r in reports) else 0


def _cmd_prune_orphans(args: argparse.Namespace) -> int:
    repos = _resolve_target_repos(args.paths, roots=args.root or ())
    active_paths: dict[str, str] = {}
    active_note = "not-checked"
    active_unavailable = False
    if args.check_orca:
        active_paths, active_note = load_orca_active_paths()
        active_unavailable = not active_note.startswith("available")

    # Dry-run is the default; --apply enables mutations unless --dry-run is explicitly forced.
    do_apply = bool(args.apply and not args.dry_run)
    reports = [
        prune_orphans(
            repo,
            apply=do_apply,
            remove_merged=args.remove_merged,
            include_ignored=args.include_ignored,
            prune_unreachable=args.prune_unreachable,
            allow_local_base=args.allow_local_base,
            active_paths=active_paths,
            active_check_unavailable=active_unavailable,
        )
        for repo in repos
    ]

    if args.json:
        _emit_json({
            "schema": "git-worktree-accel.prune.v1",
            "dry_run": not do_apply,
            "remove_merged": bool(args.remove_merged),
            "include_ignored": bool(args.include_ignored),
            "prune_unreachable": bool(args.prune_unreachable),
            "active_session_check": active_note,
            "repos": [asdict(r) for r in reports],
        })
    else:
        print(format_prune_text(reports))

    refused = do_apply and any(a.status == "refused" for r in reports for a in r.actions)
    return 1 if refused or any(r.errors for r in reports) else 0


def _cmd_bench(args: argparse.Namespace) -> int:
    if args.repo:
        report = run_repo_benchmark(
            args.repo,
            status_runs=args.runs,
            worktree_runs=args.worktree_runs,
        )
        if args.json:
            _emit_json(asdict(report))
        else:
            print(format_repo_bench_text(report))
        return 0 if (report.status == "ok" and report.cleanup_verified) else 1

    try:
        report = run_synthetic_benchmark(
            file_count=args.files,
            commit_count=args.commits,
            status_runs=args.runs,
            worktree_runs=args.worktree_runs,
            include_fsmonitor=args.with_fsmonitor,
            keep_temp=args.keep_temp,
        )
    except (RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"Benchmark failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        _emit_json(asdict(report))
    else:
        print(format_synthetic_bench_text(report))
    return 0 if report.cleanup_verified else 1


def _timeout_seconds(text: str) -> float:
    value = float(text)
    if not 0 <= value < float("inf"):
        raise argparse.ArgumentTypeError("must be 0 or more")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="git-worktree-accel",
        description=(
            "Find Git worktrees left behind by parallel coding agents, remove the "
            "merged ones, and tune git status on Windows."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    # audit
    p_audit = sub.add_parser(
        "audit",
        help="Inspect repo-local NTFS Git tuning settings (strictly read-only).",
    )
    p_audit.add_argument("paths", nargs="*", help="Target repository path(s) (defaults to current repo).")
    p_audit.add_argument("--root", action="append", help="Scan a root directory for primary git repos (repeatable).")
    p_audit.add_argument("--no-fsmonitor", action="store_true", help="Exclude core.fsmonitor from the audit profile.")
    p_audit.add_argument(
        "--defender-commands",
        action="store_true",
        help="Print copy-pasteable Windows Defender exclusion commands (never executed automatically).",
    )
    p_audit.add_argument(
        "--no-process-exclusions",
        action="store_true",
        help="Omit git.exe process exclusions from the Defender command preview.",
    )
    p_audit.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    p_audit.set_defaults(func=_cmd_audit)

    # apply
    p_apply = sub.add_parser(
        "apply",
        help="Apply safe repo-local NTFS Git tuning, commit-graph, and multi-pack-index.",
    )
    p_apply.add_argument("paths", nargs="*", help="Target repository path(s) (defaults to current repo).")
    p_apply.add_argument("--root", action="append", help="Scan a root directory for primary git repos (repeatable).")
    p_apply.add_argument("--dry-run", action="store_true", help="Preview changes without modifying git config or indexes.")
    p_apply.add_argument("--no-fsmonitor", action="store_true", help="Skip enabling core.fsmonitor.")
    p_apply.add_argument("--skip-commit-graph", action="store_true", help="Skip writing commit-graph.")
    p_apply.add_argument("--skip-midx", action="store_true", help="Skip writing multi-pack-index.")
    p_apply.add_argument(
        "--defender-commands",
        action="store_true",
        help="Print copy-pasteable Windows Defender exclusion commands (never executed automatically).",
    )
    p_apply.add_argument(
        "--no-process-exclusions",
        action="store_true",
        help="Omit git.exe process exclusions from the Defender command preview.",
    )
    p_apply.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    p_apply.set_defaults(func=_cmd_apply)

    # doctor
    p_doc = sub.add_parser(
        "doctor",
        help="Read-only worktree hygiene scanner for parallel coding agents.",
    )
    p_doc.add_argument("paths", nargs="*", help="Target repository path(s) (defaults to current repo).")
    p_doc.add_argument("--root", action="append", help="Scan a root directory for primary git repos (repeatable).")
    p_doc.add_argument(
        "--stale-days",
        type=float,
        default=DEFAULT_STALE_DAYS,
        help=f"Primary checkout lag threshold in days (default: {DEFAULT_STALE_DAYS}).",
    )
    p_doc.add_argument(
        "--allow-local-base",
        action="store_true",
        help="Allow falling back to local main/master when no origin remote exists.",
    )
    p_doc.add_argument(
        "--check-orca",
        action="store_true",
        help="Query `orca worktree ps --json` (read-only) to protect live Orca sessions (fails closed if unavailable).",
    )
    p_doc.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        help=f"Parallel read-only git worker threads per repo (default: {DEFAULT_WORKERS}).",
    )
    p_doc.add_argument("--verbose", action="store_true", help="Show primary and all linked worktree details.")
    p_doc.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    p_doc.set_defaults(func=_cmd_doctor)

    # prune-orphans
    p_prune = sub.add_parser(
        "prune-orphans",
        help="Dry-run-by-default pruner for orphaned .git/worktrees metadata (and optional merged clean worktrees).",
    )
    p_prune.add_argument("paths", nargs="*", help="Target repository path(s) (defaults to current repo).")
    p_prune.add_argument("--root", action="append", help="Scan a root directory for primary git repos (repeatable).")
    p_prune.add_argument(
        "--dry-run",
        action="store_true",
        help="Force dry-run preview without modifying anything (default behavior when --apply is omitted).",
    )
    p_prune.add_argument(
        "--apply",
        action="store_true",
        help=(
            "Clear Git's entries for worktree folders that no longer exist. Refuses an entry "
            "whose commit is not on any branch or tag."
        ),
    )
    p_prune.add_argument(
        "--remove-merged",
        action="store_true",
        help=(
            "Also remove clean, unlocked, merged worktrees (with --apply). By default it refuses "
            "worktrees that hold gitignored files. A new worktree with no commits counts as merged, "
            "and only live Orca sessions can be detected (--check-orca), so lock a worktree that "
            "another tool is using."
        ),
    )
    p_prune.add_argument(
        "--include-ignored",
        action="store_true",
        help="With --remove-merged, also remove worktrees that hold gitignored files such as .env, deleting those files.",
    )
    p_prune.add_argument(
        "--prune-unreachable",
        action="store_true",
        help="With --apply, also clear entries that hold the only reference to a commit. Prints each commit id.",
    )
    p_prune.add_argument(
        "--allow-local-base",
        action="store_true",
        help="Allow local main/master as merge base when no origin remote exists.",
    )
    p_prune.add_argument(
        "--check-orca",
        action="store_true",
        help="Query `orca worktree ps --json` (read-only) to protect live Orca sessions (fails closed if unavailable).",
    )
    p_prune.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    p_prune.set_defaults(func=_cmd_prune_orphans)

    # bench
    p_bench = sub.add_parser(
        "bench",
        help="Reproducible synthetic baseline-vs-tuned NTFS benchmark (or non-destructive existing-repo benchmark).",
    )
    p_bench.add_argument(
        "--repo",
        help="Benchmark an existing repository non-destructively instead of generating a synthetic temp repo.",
    )
    p_bench.add_argument("--files", type=int, default=400, help="Number of files in synthetic benchmark repo (default: 400).")
    p_bench.add_argument("--commits", type=int, default=15, help="Number of commits in synthetic benchmark repo (default: 15).")
    p_bench.add_argument("--runs", type=int, default=5, help="Number of git status timing samples (default: 5).")
    p_bench.add_argument("--worktree-runs", type=int, default=3, help="Number of worktree add/remove cycles (default: 3).")
    p_bench.add_argument(
        "--with-fsmonitor",
        action="store_true",
        help="Include Git built-in fsmonitor in the tuned synthetic phase (daemon is stopped during cleanup).",
    )
    p_bench.add_argument("--keep-temp", action="store_true", help="Keep synthetic benchmark directory after completion.")
    p_bench.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    p_bench.set_defaults(func=_cmd_bench)

    for command in (p_audit, p_apply, p_doc, p_prune, p_bench):
        command.add_argument(
            "--git-timeout",
            type=_timeout_seconds,
            metavar="SECONDS",
            help=(
                "Time limit for each Git command; 0 means no limit "
                f"(default: {DEFAULT_READ_TIMEOUT:g} for reads, {DEFAULT_WRITE_TIMEOUT:g} for writes)."
            ),
        )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    set_git_timeout(args.git_timeout)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
