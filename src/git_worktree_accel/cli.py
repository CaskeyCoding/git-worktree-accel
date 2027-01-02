"""Command-line interface for git-worktree-accel."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import os
import sys
from typing import Sequence

from . import __version__
from .agents import load_orca_active_paths
from .git_ops import DEFAULT_TIMEOUT, GitError, discover_repos, set_git_timeout
from .hygiene import DEFAULT_STALE_DAYS, DEFAULT_WORKERS, format_report_text, inspect_repo
from .tuning import audit_repo, build_defender_commands, format_audit_text

REPORT_ONLY_SINCE = "0.2.0"
REMOVED_COMMANDS = ("apply", "bench")
REMOVED_FLAGS = (
    "--apply",
    "--dry-run",
    "--force",
    "--include-ignored",
    "--prune-unreachable",
    "--remove-merged",
    "--skip-commit-graph",
    "--skip-midx",
    "--yes",
    "-f",
    "-y",
)


def find_removed_option(argv: Sequence[str]) -> str | None:
    """Return the first command or flag that older versions used to change a repository."""
    command = next((arg for arg in argv if not arg.startswith("-")), None)
    if command in REMOVED_COMMANDS:
        return command
    return next((arg.partition("=")[0] for arg in argv if arg.partition("=")[0] in REMOVED_FLAGS), None)


def _targets(args: argparse.Namespace) -> list[str]:
    paths = [os.path.abspath(os.path.expanduser(p)) for p in args.paths]
    if args.root:
        paths += discover_repos(args.root)
    elif not paths:
        paths = [os.getcwd()]
    return list(dict.fromkeys(paths))


def _print_json(payload: dict) -> None:
    print(json.dumps(payload, indent=2))


def _cmd_doctor(args: argparse.Namespace) -> int:
    active: dict[str, str] = {}
    active_error = None
    if args.check_orca:
        active, note = load_orca_active_paths()
        active_error = None if note.startswith("available") else note
    reports = [
        inspect_repo(
            path,
            active_paths=active,
            active_error=active_error,
            stale_days=args.stale_days,
            allow_local_base=args.allow_local_base,
            workers=args.workers,
        )
        for path in _targets(args)
    ]
    if args.json:
        _print_json({
            "schema": "git-worktree-accel.doctor.v2",
            "report_only": True,
            "repos": [asdict(r) for r in reports],
        })
    else:
        print(format_report_text(reports, verbose=args.verbose, encoding=sys.stdout.encoding or "utf-8"))
    return 1 if any(r.errors for r in reports) else 0


def _cmd_audit(args: argparse.Namespace) -> int:
    targets = _targets(args)
    reports = [audit_repo(path, include_fsmonitor=not args.no_fsmonitor) for path in targets]
    defender = None
    if args.defender_commands:
        defender = build_defender_commands(targets, include_git_processes=not args.no_process_exclusions)
    if args.json:
        _print_json({
            "schema": "git-worktree-accel.audit.v2",
            "report_only": True,
            "repos": [asdict(r) for r in reports],
            "defender_preview": asdict(defender) if defender else None,
        })
    else:
        print(format_audit_text(reports, defender=defender))
    return 1 if any(r.error for r in reports) else 0


def _timeout_seconds(text: str) -> float:
    value = float(text)
    if not 0 <= value < float("inf"):
        raise argparse.ArgumentTypeError("must be 0 or more")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="git-worktree-accel",
        description=(
            "Report which Git worktrees and branches left behind by coding agents are safe to remove, "
            "and print the Git commands. It never changes a repository."
        ),
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("paths", nargs="*", help="Repository path(s). Default: the current folder.")
    common.add_argument("--root", action="append", help="Also report on each repository in this folder (repeatable).")
    common.add_argument("--json", action="store_true", help="Print JSON.")
    common.add_argument(
        "--git-timeout",
        type=_timeout_seconds,
        default=DEFAULT_TIMEOUT,
        metavar="SECONDS",
        help=f"Time limit for each Git command; 0 means no limit (default: {DEFAULT_TIMEOUT:g}).",
    )

    for name, text in (
        ("doctor", "Report which worktrees and branches are safe to remove, with the Git commands."),
        ("prune-orphans", "Same report as doctor. It no longer prunes."),
    ):
        cmd = sub.add_parser(name, help=text, description=text, parents=[common], allow_abbrev=False)
        cmd.add_argument(
            "--allow-local-base",
            action="store_true",
            help="Compare with local main or master if origin has no default branch.",
        )
        cmd.add_argument(
            "--check-orca",
            action="store_true",
            help="Keep worktrees that are open in Orca. If Orca cannot be asked, no worktree is called safe.",
        )
        cmd.add_argument(
            "--stale-days",
            type=float,
            default=DEFAULT_STALE_DAYS,
            help=f"Say so when the main checkout is this many days old (default: {DEFAULT_STALE_DAYS:g}).",
        )
        cmd.add_argument(
            "--workers", type=int, default=DEFAULT_WORKERS, help=f"Parallel checks (default: {DEFAULT_WORKERS})."
        )
        cmd.add_argument("--verbose", action="store_true", help="Also show commit ids.")
        cmd.set_defaults(func=_cmd_doctor)

    text = "Report Git settings that affect speed on Windows, with the commands to change them."
    audit = sub.add_parser("audit", help=text, description=text, parents=[common], allow_abbrev=False)
    audit.add_argument("--no-fsmonitor", action="store_true", help="Leave out core.fsmonitor.")
    audit.add_argument(
        "--defender-commands", action="store_true", help="Also print Windows Defender exclusion commands."
    )
    audit.add_argument(
        "--no-process-exclusions", action="store_true", help="Leave git.exe and ssh.exe out of those commands."
    )
    audit.set_defaults(func=_cmd_audit)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    for stream in (sys.stdout, sys.stderr):
        # A redirected Windows console can use a code page that lacks a path's characters.
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    removed = find_removed_option(argv)
    if removed:
        print(
            f"git-worktree-accel: {removed} was removed: this tool is report-only since version {REPORT_ONLY_SINCE}.",
            file=sys.stderr,
        )
        return 2
    args = build_parser().parse_args(argv)
    set_git_timeout(args.git_timeout)
    try:
        return int(args.func(args))
    except GitError as exc:
        print(f"git-worktree-accel: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
