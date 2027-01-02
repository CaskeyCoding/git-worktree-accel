"""Recognize which coding agent made a worktree, and which ones Orca has open."""

from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Sequence

from .git_ops import find_program, norm_path, program_folders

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


def load_orca_active_paths(targets: Sequence[str], timeout: float = 20.0) -> tuple[dict[str, str], str]:
    """Optionally query ``orca worktree ps --json`` (read-only) for live sessions."""
    env_orca = os.environ.get("ORCA_CLI_COMMAND")
    if env_orca and os.path.isabs(env_orca) and os.path.isfile(env_orca):
        orca_exe: str | None = env_orca
    else:
        orca_exe = find_program("orca", *targets, suffixes=(".exe", ".cmd", ".bat"))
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
            env={**os.environ, "PATH": os.pathsep.join(program_folders(*targets))},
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
