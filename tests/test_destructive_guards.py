"""Every path that deletes something must keep work it cannot prove is saved elsewhere."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

from git_worktree_accel import bench, git_ops, hygiene
from git_worktree_accel.cli import main

from .conftest import git_run, init_synthetic_repo


@pytest.fixture
def repo(tmp_path: Path, git_env_fixture: dict[str, str], monkeypatch) -> Path:
    for key, value in git_env_fixture.items():
        if key.startswith("GIT_") or key == "LC_ALL":
            monkeypatch.setenv(key, value)
    path = tmp_path / "repo"
    init_synthetic_repo(path, git_env_fixture, with_commit=True, with_origin=True)
    (path / ".gitignore").write_text(".env\nbuild/\n", encoding="utf-8")
    git_run(path, "add", ".gitignore", env=git_env_fixture)
    git_run(path, "commit", "-q", "-m", "ignore", env=git_env_fixture)
    git_run(path, "push", "-q", "origin", "main", env=git_env_fixture)
    return path


def _add(repo: Path, name: str, env: dict[str, str], *, detach: bool = False) -> Path:
    wt = repo.parent / name
    flags = ["--detach"] if detach else ["-b", name]
    git_run(repo, "worktree", "add", *flags, str(wt), "HEAD", env=env)
    return wt


def _commit(wt: Path, env: dict[str, str]) -> str:
    (wt / "work.txt").write_text("only copy\n", encoding="utf-8")
    git_run(wt, "add", "work.txt", env=env)
    git_run(wt, "commit", "-q", "-m", "only copy", env=env)
    return git_run(wt, "rev-parse", "HEAD", env=env).stdout.strip()


def _prune(capsys, repo: Path, *flags: str) -> tuple[int, dict[str, dict], dict]:
    capsys.readouterr()
    rc = main(["prune-orphans", str(repo), "--json", *flags])
    rep = json.loads(capsys.readouterr().out)["repos"][0]
    return rc, {Path(a["target"]).name: a for a in rep["actions"]}, rep


def _admin_names(repo: Path) -> set[str]:
    root = repo / ".git" / "worktrees"
    return {p.name for p in root.iterdir()} if root.is_dir() else set()


# --- hidden edits ---------------------------------------------------------


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_hidden_edit_keeps_the_worktree_as_dirty(repo, git_env_fixture, capsys, flag) -> None:
    wt = _add(repo, "hidden-edit", git_env_fixture)
    git_run(wt, "update-index", flag, "README.txt", env=git_env_fixture)
    (wt / "README.txt").write_text("local edit\n", encoding="utf-8")

    _prune(capsys, repo, "--apply", "--remove-merged", "--include-ignored")
    assert (wt / "README.txt").is_file()
    assert (wt / "README.txt").read_text(encoding="utf-8") == "local edit\n"

    assert main(["doctor", str(repo), "--json"]) == 0
    entries = json.loads(capsys.readouterr().out)["repos"][0]["worktrees"]
    entry = next(w for w in entries if Path(w["path"]).name == "hidden-edit")
    assert entry["category"] == "dirty"
    assert "skip-worktree or assume-unchanged" in entry["reason"]


def test_absent_skip_worktree_file_does_not_block_removal(repo, git_env_fixture, capsys) -> None:
    """A sparse checkout marks absent files skip-worktree. There is no edit to lose."""
    wt = _add(repo, "sparse", git_env_fixture)
    git_run(wt, "update-index", "--skip-worktree", "README.txt", env=git_env_fixture)
    (wt / "README.txt").unlink()
    rc, actions, _ = _prune(capsys, repo, "--apply", "--remove-merged")
    assert rc == 0
    assert actions["sparse"]["status"] == "done"
    assert not wt.exists()


# --- commits only the metadata points to ----------------------------------


def test_prune_keeps_entry_holding_the_only_reference_to_a_commit(repo, git_env_fixture, capsys) -> None:
    lost = _add(repo, "detached-gone", git_env_fixture, detach=True)
    sha = _commit(lost, git_env_fixture)
    plain = _add(repo, "branch-gone", git_env_fixture)
    shutil.rmtree(lost)
    shutil.rmtree(plain)

    dry_rc, dry, _ = _prune(capsys, repo)
    rc, actions, _ = _prune(capsys, repo, "--apply")

    assert _admin_names(repo) == {"detached-gone"}
    assert not (repo / ".git" / "worktrees" / "detached-gone" / "locked").exists()
    assert (dry_rc, rc) == (0, 1)
    for found in (dry, actions):
        assert found["detached-gone"]["status"] == "refused"
        assert found["detached-gone"]["commit"] == sha
    assert actions["branch-gone"]["status"] == "done"
    main(["prune-orphans", str(repo)])
    assert f"git branch <name> {sha}" in capsys.readouterr().out


def test_prune_unreachable_flag_opts_in_and_prints_the_commit(repo, git_env_fixture, capsys) -> None:
    wt = _add(repo, "detached-gone", git_env_fixture, detach=True)
    sha = _commit(wt, git_env_fixture)
    shutil.rmtree(wt)
    assert main(["prune-orphans", str(repo), "--apply", "--prune-unreachable"]) == 0
    assert sha in capsys.readouterr().out
    assert _admin_names(repo) == set()


@pytest.mark.parametrize("ref", ["branch", "tag"])
def test_detached_commit_saved_by_a_ref_is_pruned(repo, git_env_fixture, capsys, ref) -> None:
    wt = _add(repo, "saved", git_env_fixture, detach=True)
    sha = _commit(wt, git_env_fixture)
    git_run(repo, ref, "keep", sha, env=git_env_fixture)
    shutil.rmtree(wt)
    rc, actions, _ = _prune(capsys, repo, "--apply")
    assert rc == 0
    assert actions["saved"]["status"] == "done"
    assert _admin_names(repo) == set()


def test_prune_refuses_entry_with_unreadable_head(repo, git_env_fixture, capsys) -> None:
    wt = _add(repo, "broken", git_env_fixture, detach=True)
    shutil.rmtree(wt)
    (repo / ".git" / "worktrees" / "broken" / "gitdir").unlink()
    (repo / ".git" / "worktrees" / "broken" / "HEAD").write_text("garbage\n", encoding="utf-8")
    rc, actions, _ = _prune(capsys, repo, "--apply")
    assert _admin_names(repo) == {"broken"}
    assert rc == 1
    assert actions["broken"]["status"] == "refused"


# --- timeouts and partial removals ----------------------------------------


def _interrupt_removal(monkeypatch, *, delete: bool) -> None:
    real = hygiene.run_git

    def fake(path, args, **kwargs):
        if list(args[:2]) == ["worktree", "remove"]:
            if delete:
                (Path(args[2]) / "README.txt").unlink()
            raise subprocess.TimeoutExpired(["git", *args], 1)
        return real(path, args, **kwargs)

    monkeypatch.setattr(hygiene, "run_git", fake)


def test_timed_out_removal_reports_what_remains_and_continues(repo, git_env_fixture, capsys, monkeypatch) -> None:
    first = _add(repo, "a-first", git_env_fixture)
    second = _add(repo, "b-second", git_env_fixture)
    _interrupt_removal(monkeypatch, delete=True)
    rc, actions, rep = _prune(capsys, repo, "--apply", "--remove-merged")
    assert rc == 1
    for wt in (first, second):
        act = actions[wt.name]
        assert act["status"] == "incomplete"
        assert "timed out" in act["detail"]
        assert "2 file(s) remain" in act["detail"]  # .git and .gitignore
        assert any(wt.name in err for err in rep["errors"])


def test_timed_out_removal_that_deleted_nothing_says_so(repo, git_env_fixture, capsys, monkeypatch) -> None:
    _add(repo, "whole", git_env_fixture)
    _interrupt_removal(monkeypatch, delete=False)
    rc, actions, _ = _prune(capsys, repo, "--apply", "--remove-merged")
    assert rc == 1
    assert actions["whole"]["status"] == "error"
    assert "nothing was deleted" in actions["whole"]["detail"]


@pytest.mark.parametrize(
    "command",
    [["audit"], ["apply"], ["doctor"], ["prune-orphans"], ["bench", "--repo"]],
    ids=lambda c: c[0],
)
def test_every_command_reports_a_timeout_without_a_traceback(repo, capsys, command) -> None:
    rc = main([*command, str(repo), "--git-timeout", "0.0001"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "timed out" in captured.out + captured.err


def test_synthetic_bench_reports_a_timeout(capsys) -> None:
    rc = main(["bench", "--files", "5", "--commits", "1", "--git-timeout", "0.0001"])
    assert rc == 1
    assert "timed out" in capsys.readouterr().err


def test_bench_timeout_leaves_no_folder_or_registration(repo, git_env_fixture, tmp_path, monkeypatch) -> None:
    real = bench.run_git
    calls = {"remove": 0}

    def fake(path, args, **kwargs):
        if list(args[:2]) == ["worktree", "remove"]:
            calls["remove"] += 1
            if calls["remove"] == 1:
                (Path(args[-1]) / ".git").unlink()  # the partial state Git refuses to clean up
                raise subprocess.TimeoutExpired(["git", *args], 1)
        return real(path, args, **kwargs)

    monkeypatch.setattr(bench, "run_git", fake)
    temp = tmp_path / "bench-temp"
    temp.mkdir()
    report = bench.run_repo_benchmark(repo, status_runs=1, temp_dir=temp, env=git_env_fixture)
    assert report.status == "error"
    assert "timed out" in (report.error or "")
    assert list(temp.iterdir()) == []
    assert _admin_names(repo) == set()
    assert report.cleanup_verified is True


def test_timeout_stops_git_and_its_child_processes(tmp_path) -> None:
    marker = tmp_path / "marker"
    child = f"import time; time.sleep(4); open({str(marker)!r}, 'w').close()"
    parent = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}])"
    args = ["-c", parent if os.name == "nt" else child]
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        git_ops.run_git(None, args, git_exe=sys.executable, timeout=1.0)
    assert time.monotonic() - started < 3.5
    time.sleep(4)
    assert not marker.exists()


# --- linked folders -------------------------------------------------------


@pytest.mark.skipif(os.name != "nt", reason="junctions are Windows only")
@pytest.mark.parametrize("target_has_file", [True, False])
def test_deep_junction_is_never_removed(repo, git_env_fixture, capsys, target_has_file) -> None:
    wt = _add(repo, "deep", git_env_fixture)
    shared = repo.parent / "shared"
    shared.mkdir()
    if target_has_file:
        (shared / "keep.txt").write_text("keep\n", encoding="utf-8")
    deep = wt / "build" / "1" / "2" / "3" / "4"
    deep.mkdir(parents=True)
    subprocess.run(["cmd", "/c", "mklink", "/J", str(deep / "link"), str(shared)], check=True, capture_output=True)
    try:
        rc, actions, _ = _prune(capsys, repo, "--apply", "--remove-merged", "--include-ignored")
        assert rc == 1
        assert actions["deep"]["status"] == "refused"
        assert "junction" in actions["deep"]["detail"]
        assert (wt / "README.txt").exists()
        assert shared.is_dir()
        assert (shared / "keep.txt").exists() is target_has_file
    finally:
        if os.path.lexists(deep / "link"):
            os.rmdir(deep / "link")


# --- help text ------------------------------------------------------------


def test_help_states_the_limits(capsys) -> None:
    with pytest.raises(SystemExit):
        main(["prune-orphans", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "refuses worktrees that hold gitignored files" in text
    assert "only live Orca sessions can be detected" in text


# --- the README "never removed" list, with every opt-in flag set ------------

ALL_FLAGS = ("--apply", "--remove-merged", "--include-ignored", "--prune-unreachable")


def _edit(wt: Path, repo: Path, env: dict[str, str]) -> None:
    (wt / "README.txt").write_text("edit\n", encoding="utf-8")


def _stage(wt: Path, repo: Path, env: dict[str, str]) -> None:
    (wt / "staged.txt").write_text("staged\n", encoding="utf-8")
    git_run(wt, "add", "staged.txt", env=env)


def _untracked(wt: Path, repo: Path, env: dict[str, str]) -> None:
    (wt / "notes.txt").write_text("notes\n", encoding="utf-8")


def _lock(wt: Path, repo: Path, env: dict[str, str]) -> None:
    git_run(repo, "worktree", "lock", str(wt), env=env)


def _unmerged(wt: Path, repo: Path, env: dict[str, str]) -> None:
    _commit(wt, env)


def _unmerged_detached(wt: Path, repo: Path, env: dict[str, str]) -> None:
    git_run(wt, "checkout", "-q", "--detach", env=env)
    _commit(wt, env)


def _nested_repo(wt: Path, repo: Path, env: dict[str, str]) -> None:
    (wt / "build").mkdir()
    subprocess.run(["git", "init", "-q", str(wt / "build" / "sub")], env=env, check=True)


def _nested_worktree(wt: Path, repo: Path, env: dict[str, str]) -> None:
    child = wt / "build" / "child"
    git_run(repo, "worktree", "add", "-b", "child", str(child), "HEAD", env=env)
    (child / "notes.txt").write_text("notes\n", encoding="utf-8")


def _no_origin(wt: Path, repo: Path, env: dict[str, str]) -> None:
    git_run(repo, "remote", "remove", "origin", env=env)


def _default_branch(wt: Path, repo: Path, env: dict[str, str]) -> None:
    git_run(repo, "checkout", "-q", "-b", "elsewhere", env=env)
    git_run(wt, "checkout", "-q", "main", env=env)


@pytest.mark.parametrize(
    "setup",
    [_edit, _stage, _untracked, _lock, _unmerged, _unmerged_detached, _nested_repo, _nested_worktree, _no_origin,
     _default_branch],
    ids=lambda f: f.__name__.strip("_"),
)
def test_never_removed_even_with_every_flag(repo, git_env_fixture, capsys, setup) -> None:
    wt = _add(repo, "kept", git_env_fixture)
    setup(wt, repo, git_env_fixture)
    before = sorted(str(p.relative_to(wt)) for p in wt.rglob("*"))
    _, actions, _ = _prune(capsys, repo, *ALL_FLAGS)
    assert "kept" not in actions
    assert sorted(str(p.relative_to(wt)) for p in wt.rglob("*")) == before
    assert "kept" in _admin_names(repo)


def test_branch_is_kept_when_its_worktree_is_removed(repo, git_env_fixture, capsys) -> None:
    wt = _add(repo, "merged", git_env_fixture)
    _prune(capsys, repo, *ALL_FLAGS)
    assert not wt.exists()
    assert git_run(repo, "branch", "--list", "merged", env=git_env_fixture).stdout.strip() == "merged"


def test_unavailable_orca_check_removes_no_worktree(repo, git_env_fixture, capsys, monkeypatch) -> None:
    wt = _add(repo, "merged", git_env_fixture)
    monkeypatch.setattr("git_worktree_accel.cli.load_orca_active_paths", lambda: ({}, "unavailable (test)"))
    _prune(capsys, repo, *ALL_FLAGS, "--check-orca")
    assert wt.exists()


@pytest.mark.skipif(os.name != "nt", reason="junctions are Windows only")
@pytest.mark.parametrize("target_has_file", [True, False])
def test_shallow_junction_is_never_removed(repo, git_env_fixture, capsys, target_has_file) -> None:
    wt = _add(repo, "linked", git_env_fixture)
    shared = repo.parent / "shared"
    shared.mkdir()
    if target_has_file:
        (shared / "keep.txt").write_text("keep\n", encoding="utf-8")
    subprocess.run(["cmd", "/c", "mklink", "/J", str(wt / "build"), str(shared)], check=True, capture_output=True)
    try:
        _prune(capsys, repo, *ALL_FLAGS)
        assert (wt / "README.txt").exists()
        assert (shared / "keep.txt").exists() is target_has_file
    finally:
        os.rmdir(wt / "build")


@pytest.mark.skipif(os.name == "nt", reason="creating symlinks needs extra rights on Windows")
def test_ignored_symlink_is_never_removed(repo, git_env_fixture, capsys) -> None:
    wt = _add(repo, "linked", git_env_fixture)
    (wt / ".env").symlink_to(repo / "README.txt")
    _, actions, _ = _prune(capsys, repo, *ALL_FLAGS)
    assert "linked" not in actions
    assert (wt / ".env").is_symlink()


def test_folder_left_behind_is_incomplete_even_if_git_reports_success(
    repo, git_env_fixture, capsys, monkeypatch
) -> None:
    wt = _add(repo, "left", git_env_fixture)
    real = hygiene.run_git

    def fake(path, args, **kwargs):
        result = real(path, args, **kwargs)
        if list(args[:2]) == ["worktree", "remove"]:
            wt.mkdir()
            (wt / "leftover").write_text("x", encoding="utf-8")
        return result

    monkeypatch.setattr(hygiene, "run_git", fake)
    rc, actions, _ = _prune(capsys, repo, "--apply", "--remove-merged")
    assert (rc, actions["left"]["status"]) == (1, "incomplete")
    assert "1 file(s) remain" in actions["left"]["detail"]


def test_finished_removal_is_done_even_if_the_limit_was_reached(repo, git_env_fixture, capsys, monkeypatch) -> None:
    wt = _add(repo, "finished", git_env_fixture)
    real = hygiene.run_git

    def fake(path, args, **kwargs):
        result = real(path, args, **kwargs)
        if list(args[:2]) == ["worktree", "remove"]:
            raise subprocess.TimeoutExpired(["git", *args], 1)
        return result

    monkeypatch.setattr(hygiene, "run_git", fake)
    rc, actions, _ = _prune(capsys, repo, "--apply", "--remove-merged")
    assert (rc, actions["finished"]["status"]) == (0, "done")
    assert not wt.exists()
