"""Tests for worktree doctor classification and dry-run-by-default orphan pruning."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

from git_worktree_accel.hygiene import (
    infer_agent_hint,
    inspect_repo,
    parse_orca_active_worktrees,
    prune_orphans,
)

from .conftest import git_run, init_synthetic_repo


def _add_worktree(
    repo: Path,
    wt_path: Path,
    env: dict[str, str],
    *,
    branch: str | None = None,
    detach: bool = False,
) -> None:
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    if detach:
        git_run(repo, "worktree", "add", "--detach", str(wt_path), "HEAD", env=env)
    else:
        assert branch is not None
        git_run(repo, "worktree", "add", "-b", branch, str(wt_path), "HEAD", env=env)


def test_agent_hint_detection() -> None:
    assert infer_agent_hint(r"C:\work\repo\.claude\worktrees\feat-1", "feat-1") == "claude-code"
    assert infer_agent_hint(r"C:\work\repo\.codex\worktrees\fix-2", "fix-2") == "codex"
    assert infer_agent_hint(r"C:\work\repo\.cursor\worktrees\ui-3", "ui-3") == "cursor"
    assert infer_agent_hint(r"C:\work\orca\workspaces\repo\task-4", "task-4") == "orca"
    assert infer_agent_hint(r"C:\work\wt-manual", "feature/manual") == "git-worktree"


def test_doctor_classifies_all_worktree_states_safely(tmp_path: Path, git_env_fixture: dict[str, str]) -> None:
    repo = tmp_path / "repo"
    init_synthetic_repo(repo, git_env_fixture, with_commit=True, with_origin=True)

    # 1. Clean merged worktree (ancestor of origin/main)
    wt_merged = tmp_path / "wts" / ".claude" / "worktrees" / "merged-feat"
    _add_worktree(repo, wt_merged, git_env_fixture, branch="feat/merged")

    # 2. Dirty worktree (must never be removable even though HEAD is ancestor)
    wt_dirty = tmp_path / "wts" / "dirty-feat"
    _add_worktree(repo, wt_dirty, git_env_fixture, branch="feat/dirty")
    (wt_dirty / "untracked.tmp").write_text("wip\n", encoding="utf-8")

    # 3. Unmerged worktree (has new commit not in origin/main)
    wt_unmerged = tmp_path / "wts" / ".codex" / "worktrees" / "unmerged-feat"
    _add_worktree(repo, wt_unmerged, git_env_fixture, branch="feat/unmerged")
    (wt_unmerged / "new.txt").write_text("unpushed work\n", encoding="utf-8")
    git_run(wt_unmerged, "add", "new.txt", env=git_env_fixture)
    git_run(wt_unmerged, "commit", "-q", "-m", "unmerged commit", env=git_env_fixture)

    # 4. Locked worktree (must stay protected)
    wt_locked = tmp_path / "wts" / "locked-feat"
    _add_worktree(repo, wt_locked, git_env_fixture, branch="feat/locked")
    git_run(repo, "worktree", "lock", "--reason", "agent-hold", str(wt_locked), env=git_env_fixture)

    # 5. Detached clean ancestor worktree
    wt_detached = tmp_path / "wts" / "detached-clean"
    _add_worktree(repo, wt_detached, git_env_fixture, detach=True)

    # 6. Orphaned/prunable worktree (directory deleted externally)
    wt_orphan = tmp_path / "wts" / "orphan-gone"
    _add_worktree(repo, wt_orphan, git_env_fixture, branch="feat/orphan")
    shutil.rmtree(wt_orphan)

    report = inspect_repo(repo, env=git_env_fixture)
    assert report.errors == []
    assert report.linked_worktrees == 6
    assert report.removable == 2  # merged + detached_ancestor
    assert report.dirty == 1
    assert report.unmerged == 1
    assert report.locked == 1
    assert report.prunable == 1
    assert report.orphan_admin_entries == 1

    by_branch = {(wt.branch or os.path.basename(wt.path)): wt for wt in report.worktrees if not wt.is_primary}
    assert by_branch["feat/merged"].category == "removable"
    assert by_branch["feat/merged"].agent_hint == "claude-code"
    assert by_branch["feat/dirty"].category == "dirty"
    assert by_branch["feat/unmerged"].category == "unmerged"
    assert by_branch["feat/unmerged"].agent_hint == "codex"
    assert by_branch["feat/locked"].category == "protected"
    assert by_branch["feat/locked"].locked is True
    assert by_branch["detached-clean"].category == "removable"
    assert by_branch["detached-clean"].merge_reason == "detached_ancestor"
    assert by_branch["feat/orphan"].category == "prunable"


def test_doctor_fails_closed_without_origin_unless_allow_local_base(
    tmp_path: Path, git_env_fixture: dict[str, str]
) -> None:
    repo = tmp_path / "local-only"
    init_synthetic_repo(repo, git_env_fixture, with_commit=True, with_origin=False)
    wt = tmp_path / "wt-local"
    _add_worktree(repo, wt, git_env_fixture, branch="feat/local")

    strict = inspect_repo(repo, allow_local_base=False, env=git_env_fixture)
    assert strict.removable == 0
    assert strict.unmerged == 1

    relaxed = inspect_repo(repo, allow_local_base=True, env=git_env_fixture)
    assert relaxed.removable == 1


def test_doctor_protects_ignored_nested_git_and_unavailable_active_check(
    tmp_path: Path, git_env_fixture: dict[str, str]
) -> None:
    repo = tmp_path / "hazard-repo"
    init_synthetic_repo(repo, git_env_fixture, with_commit=True, with_origin=True)
    (repo / ".gitignore").write_text("nested/\n", encoding="utf-8")
    git_run(repo, "add", ".gitignore", env=git_env_fixture)
    git_run(repo, "commit", "-q", "-m", "add gitignore", env=git_env_fixture)
    git_run(repo, "push", "-q", "origin", "main", env=git_env_fixture)

    wt_nested = tmp_path / "wt-nested"
    _add_worktree(repo, wt_nested, git_env_fixture, branch="feat/nested")
    # Put an ignored nested git checkout inside the otherwise clean worktree.
    nested_repo = wt_nested / "nested" / "subrepo"
    nested_repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(nested_repo)], env=git_env_fixture, check=True)

    rep = inspect_repo(repo, env=git_env_fixture)
    wt_entry = next(w for w in rep.worktrees if not w.is_primary)
    assert wt_entry.category == "protected"
    assert wt_entry.removable is False
    assert "ignored-nested-git" in wt_entry.reason

    # Fail-closed when active session check was requested but unavailable.
    wt_clean = tmp_path / "wt-clean"
    _add_worktree(repo, wt_clean, git_env_fixture, branch="feat/clean")
    fail_closed = inspect_repo(repo, active_check_unavailable=True, env=git_env_fixture)
    assert fail_closed.removable == 0


def test_prune_orphans_dry_run_and_apply_preserve_locked_and_dirty(
    tmp_path: Path, git_env_fixture: dict[str, str]
) -> None:
    repo = tmp_path / "prune-repo"
    init_synthetic_repo(repo, git_env_fixture, with_commit=True, with_origin=True)

    wt_merged = tmp_path / "wt-merged"
    _add_worktree(repo, wt_merged, git_env_fixture, branch="feat/merged")

    wt_dirty = tmp_path / "wt-dirty"
    _add_worktree(repo, wt_dirty, git_env_fixture, branch="feat/dirty")
    (wt_dirty / "edit.txt").write_text("dirty\n", encoding="utf-8")

    wt_locked = tmp_path / "wt-locked"
    _add_worktree(repo, wt_locked, git_env_fixture, branch="feat/locked")
    git_run(repo, "worktree", "lock", str(wt_locked), env=git_env_fixture)

    wt_orphan = tmp_path / "wt-orphan"
    _add_worktree(repo, wt_orphan, git_env_fixture, branch="feat/orphan")
    shutil.rmtree(wt_orphan)

    # Default is dry-run: zero mutations.
    dry = prune_orphans(repo, apply=False, remove_merged=True, env=git_env_fixture)
    assert dry.dry_run is True
    assert any(a.kind == "prune_metadata" and a.status == "planned" for a in dry.actions)
    assert any(a.kind == "remove_worktree" and a.status == "planned" for a in dry.actions)
    assert wt_merged.exists()
    assert len(dry.protected_locked) == 1

    # Apply metadata prune only (remove_merged=False): merged worktree remains untouched.
    meta_only = prune_orphans(repo, apply=True, remove_merged=False, env=git_env_fixture)
    assert meta_only.errors == []
    assert any(a.kind == "prune_metadata" and a.status == "done" for a in meta_only.actions)
    assert wt_merged.exists()
    assert wt_dirty.exists()
    assert wt_locked.exists()

    # After prune, zero orphan admin entries remain.
    post_meta = inspect_repo(repo, env=git_env_fixture)
    assert post_meta.prunable == 0
    assert post_meta.orphan_admin_entries == 0

    # Apply with --remove-merged removes only clean merged worktree, never dirty or locked.
    full = prune_orphans(repo, apply=True, remove_merged=True, env=git_env_fixture)
    assert full.errors == []
    assert not wt_merged.exists()
    assert wt_dirty.exists()
    assert wt_locked.exists()


def test_parse_orca_active_worktrees_ignores_archived() -> None:
    payload = {
        "result": {
            "worktrees": [
                {"path": "/tmp/active-wt", "status": "active", "isArchived": False, "liveTerminalCount": 1},
                {"path": "/tmp/archived-wt", "status": "active", "isArchived": True, "liveTerminalCount": 2},
                {"path": "/tmp/idle-wt", "status": "inactive", "isArchived": False, "liveTerminalCount": 0},
            ]
        }
    }
    active = parse_orca_active_worktrees(payload)
    assert len(active) == 1
    assert any("active-wt" in k for k in active)
