"""The tool must not change a repository, whatever it is asked to do."""

from __future__ import annotations

import argparse
import ast
import hashlib
import itertools
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

from git_worktree_accel import cli, git_ops
from git_worktree_accel.cli import REMOVED_COMMANDS, REMOVED_FLAGS, build_parser, main

from .conftest import Repo

SOURCE = Path(git_ops.__file__).parent


def snapshot(repo: Repo) -> dict[str, object]:
    """Record every file and folder, including .git, then what Git says about them."""
    state: dict[str, object] = {}
    for folder, dirs, files in os.walk(repo.root):
        for name in dirs + files:
            path = Path(folder) / name
            st = path.lstat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""
            state[str(path.relative_to(repo.root))] = (st.st_mode, st.st_size, st.st_mtime_ns, digest)
    for name, args in {
        "refs": ("for-each-ref",),
        "worktrees": ("worktree", "list", "--porcelain"),
        "stashes": ("stash", "list"),
        "objects": ("count-objects", "-v"),
    }.items():
        state[f"git {name}"] = repo.git(*args)
    return state


@pytest.fixture
def busy_repo(repo: Repo, monkeypatch) -> Repo:
    """One worktree for each kind of entry, and config that makes careless Git commands write."""
    merged = repo.add("merged")
    repo.commit(merged, "merged.txt")
    repo.git("merge", "-q", "--no-ff", "-m", "merge", "merged")
    squashed = repo.add("squashed")
    repo.commit(squashed, "squashed.txt")
    repo.commit(repo.path, "other.txt")
    repo.git("merge", "-q", "--squash", "squashed")
    repo.git("commit", "-q", "-m", "squash")
    repo.git("push", "-q")
    diverged = repo.add("diverged")
    repo.commit(diverged, "diverged.txt")
    repo.commit(repo.path, "later.txt")
    repo.git("push", "-q")
    dirty = repo.add("dirty")
    (dirty / "app.txt").write_text("edit\n", encoding="utf-8")
    repo.git("stash", "-q", cwd=dirty)
    (dirty / "untracked.txt").write_text("x\n", encoding="utf-8")
    (dirty / ".env").write_text("TOKEN=demo\n", encoding="utf-8")
    loose = repo.add("loose", detach=True)
    repo.commit(loose)
    repo.git("bisect", "start", cwd=loose)
    repo.git("branch", "merged-branch")
    repo.add("moved").rename(repo.root / "moved-away")
    repo.git("worktree", "lock", str(repo.add("locked")))
    repo.git("update-index", "--split-index", cwd=repo.add("split"))

    marker = (repo.root / "filter-ran").as_posix()
    repo.git("config", "filter.spy.clean", f"touch '{marker}'; cat")
    repo.git("config", "filter.spy.required", "true")
    (repo.path / ".git" / "info" / "attributes").write_text("app.txt filter=spy\n", encoding="utf-8")
    hook = repo.path / ".git" / "hooks" / "fsmonitor-spy"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\ntouch '{(repo.root / 'hook-ran').as_posix()}'\n", encoding="utf-8")
    hook.chmod(0o755)
    repo.git("config", "core.fsmonitor", hook.as_posix())
    # A new timestamp makes "git status" want to rewrite the index.
    later = time.time() + 5
    for folder in (repo.path, merged, squashed):
        os.utime(folder / "app.txt", (later, later))
    for gitdir in (repo.path / ".git" / "worktrees").glob("*/gitdir"):
        os.utime(gitdir, (later - 9e5, later - 9e5))
    for path in (repo.path / ".git").rglob("sharedindex.*"):
        os.utime(path, (later - 9e5, later - 9e5))
    monkeypatch.setattr(cli, "load_orca_active_paths", lambda targets: ({}, "available (0 active path(s))"))
    return repo


def _option_values(action: argparse.Action, repo: Repo) -> list[str]:
    values = {"--root": str(repo.root), "--git-timeout": "60", "--stale-days": "1", "--workers": "2"}
    flag = action.option_strings[-1]
    return [flag] if action.nargs == 0 else [flag, values[flag]]


def _subparsers() -> dict[str, argparse.ArgumentParser]:
    parser = build_parser()
    return next(a.choices for a in parser._actions if isinstance(a, argparse._SubParsersAction))


@pytest.mark.parametrize("command", ["doctor", "prune-orphans", "audit"])
def test_no_command_or_flag_changes_a_repository(busy_repo: Repo, capsys, command: str) -> None:
    options = [
        _option_values(action, busy_repo)
        for action in _subparsers()[command]._actions
        if action.option_strings and action.dest != "help"
    ]
    runs = [[], *options, list(itertools.chain(*options))]
    before = snapshot(busy_repo)
    for extra in runs:
        assert main([command, str(busy_repo.path), *extra]) == 0, (extra, capsys.readouterr())
    assert main([command, str(busy_repo.root / "merged")]) == 0  # from inside a linked worktree
    assert snapshot(busy_repo) == before
    capsys.readouterr()


def test_the_snapshot_notices_a_careless_git_command(busy_repo: Repo) -> None:
    """Plain ``git status`` writes here, so the test above can fail."""
    before = snapshot(busy_repo)
    busy_repo.git("status")
    after = snapshot(busy_repo)
    assert "filter-ran" in after and "hook-ran" in after
    assert after[os.path.join("repo", ".git", "index")] != before[os.path.join("repo", ".git", "index")]


def test_every_command_is_covered_above() -> None:
    assert set(_subparsers()) == {"doctor", "prune-orphans", "audit"}


def test_removed_flags_are_refused(busy_repo: Repo, capsys) -> None:
    before = snapshot(busy_repo)
    for command, flag in itertools.product(("doctor", "prune-orphans", "audit"), REMOVED_FLAGS):
        assert main([command, str(busy_repo.path), flag]) == 2
        out, err = capsys.readouterr()
        assert out == ""
        assert len(err.splitlines()) == 1
        assert flag in err and "report-only since version 0.2.0" in err
    assert snapshot(busy_repo) == before


@pytest.mark.parametrize("command", REMOVED_COMMANDS)
def test_removed_command_is_refused(repo: Repo, capsys, command: str) -> None:
    assert main([command, str(repo.path)]) == 2
    assert "report-only since version 0.2.0" in capsys.readouterr().err


def test_shortened_removed_flag_is_refused(repo: Repo) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["prune-orphans", str(repo.path), "--app"])
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "args",
    [
        ["worktree", "remove", "x"],
        ["worktree", "prune"],
        ["worktree", "prune", "--dry-run"],
        ["branch", "-d", "x"],
        ["config", "--local", "gc.auto", "0"],
        ["stash"],
        ["reset", "--hard"],
        ["checkout", "main"],
        ["clean", "-fd"],
        ["gc"],
        ["update-ref", "-d", "refs/heads/x"],
        ["merge-tree", "--write-tree", "a", "b"],
        ["symbolic-ref", "HEAD", "refs/heads/x"],
        ["log", "--output=x"],
        ["fetch"],
        ["ls-remote", "origin"],
        ["diff-index", "HEAD"],
    ],
    ids=" ".join,
)
def test_git_runner_refuses_commands_that_can_write(repo: Repo, args: list[str]) -> None:
    with pytest.raises(ValueError, match="read-only list"):
        git_ops.run_git(repo.path, args)


def test_source_has_no_call_that_writes_or_starts_another_program() -> None:
    """Only git_ops may start Git, and only agents may ask Orca. Nothing may touch files."""
    banned = {
        "remove", "unlink", "rmdir", "removedirs", "rmtree", "rename", "renames", "move", "write_text",
        "write_bytes", "mkdir", "makedirs", "touch", "symlink_to", "hardlink_to", "symlink", "link", "chmod",
        "utime", "truncate", "copy", "copy2", "copyfile", "copytree", "mkdtemp", "mkstemp", "system", "popen", "open",
    }  # fmt: skip
    starts = {}
    for path in SOURCE.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                assert name not in banned, f"{path.name}:{node.lineno} calls {name}"
                if name in {"run", "Popen", "call", "check_call", "check_output"}:
                    starts.setdefault(path.name, set()).add(name)
    assert starts == {"git_ops.py": {"run", "Popen"}, "agents.py": {"run"}}
    assert "GIT_WORKTREE_ACCEL" not in "".join(p.read_text(encoding="utf-8") for p in SOURCE.glob("*.py"))


# --- inherited Git variables ---------------------------------------------------


@pytest.mark.parametrize("command", ["doctor", "audit"])
def test_inherited_git_variables_do_not_change_the_repository(repo: Repo, command: str) -> None:
    other = Repo(repo.root, "other")
    other.add("other-wt")
    repo.add("own-wt")
    (repo.root / "own-wt" / "notes.txt").write_text("x\n", encoding="utf-8")
    run = [sys.executable, "-m", "git_worktree_accel", command, str(repo.path), "--json"]
    env = {**os.environ, "PYTHONPATH": str(SOURCE.parent)}
    clean = subprocess.run(run, env=env, capture_output=True, text=True, check=True).stdout
    env.update(
        GIT_DIR=str(other.path / ".git"),
        GIT_WORK_TREE=str(other.path),
        GIT_COMMON_DIR=str(other.path / ".git"),
        GIT_INDEX_FILE=str(other.path / ".git" / "index"),
        GIT_OBJECT_DIRECTORY=str(other.path / ".git" / "objects"),
        GIT_NAMESPACE="other",
        GIT_CONFIG_COUNT="1",
        GIT_CONFIG_KEY_0="status.showUntrackedFiles",
        GIT_CONFIG_VALUE_0="no",
        GIT_CONFIG_PARAMETERS="'core.worktree=/nowhere'",
    )
    assert subprocess.run(run, env=env, capture_output=True, text=True, check=True).stdout == clean
    assert "other-wt" not in clean


# --- programs found in the folder being checked -----------------------------------


def _plant(folder: Path) -> Path:
    """Put fake programs in a folder. Each leaves a mark, or fails, if it runs."""
    mark = folder.parent / "planted-ran"
    names = ("git", "orca", "sh", "ssh", "taskkill", "git-upload-pack")
    for name in names:
        (folder / name).write_text(f"#!/bin/sh\ntouch '{mark.as_posix()}'\nexit 1\n", encoding="utf-8")
        (folder / name).chmod(0o755)
        if os.name == "nt":
            for suffix in ("bat", "cmd"):
                (folder / f"{name}.{suffix}").write_text(f'@echo x>"{mark}"\n@exit /b 1\n', encoding="utf-8")
    if os.name == "nt":
        shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe", folder / "git.exe")
    return mark


@pytest.mark.parametrize("where", ["current folder", "relative PATH", "relative folder", "target on PATH", "subfolder"])
@pytest.mark.parametrize("remote", ["folder", "ssh"])
def test_a_planted_program_is_never_run(repo: Repo, where: str, remote: str) -> None:
    (repo.path / "sub").mkdir()
    (repo.root / "tools").mkdir()
    marks = [_plant(repo.path), _plant(repo.root / "tools")]
    if remote == "ssh":
        repo.git("remote", "set-url", "origin", "ssh://nobody@example.invalid/x.git")
    hidden = ("NODEFAULTCURRENTDIRECTORYINEXEPATH", "ORCA_CLI_COMMAND")
    env = {k: v for k, v in os.environ.items() if k.upper() not in hidden}
    env["PYTHONPATH"] = str(SOURCE.parent)
    cwd, target, extra = {
        "current folder": (repo.path, ".", []),
        "relative PATH": (repo.path, ".", ["", "."]),
        "relative folder": (repo.root, str(repo.path), ["tools"]),
        "target on PATH": (repo.root, str(repo.path), [str(repo.path)]),
        "subfolder": (repo.path / "sub", ".", [str(repo.path)]),
    }[where]
    env["PATH"] = os.pathsep.join([*extra, env["PATH"]])
    for command in (["doctor", target, "--check-orca"], ["audit", target]):
        proc = subprocess.run(
            [sys.executable, "-m", "git_worktree_accel", *command], cwd=cwd, env=env, capture_output=True, text=True, check=False
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not any(mark.exists() for mark in marks)


def test_git_is_an_absolute_path_outside_the_checkout(repo: Repo, monkeypatch) -> None:
    _plant(repo.path)
    monkeypatch.chdir(repo.path)
    found = Path(git_ops.find_git_exe("."))
    assert found.is_absolute() and repo.path not in found.parents
    monkeypatch.setenv("PATH", str(repo.path))
    monkeypatch.setattr(git_ops.os.path, "isfile", lambda path: Path(path).parent == repo.path)
    with pytest.raises(git_ops.GitError, match="not counting the current folder"):
        git_ops.find_git_exe(".")


def test_a_planted_taskkill_is_never_run(repo: Repo, monkeypatch) -> None:
    started = []
    monkeypatch.setattr(git_ops.subprocess, "run", lambda cmd, **kw: started.append(cmd[0]))
    proc = subprocess.Popen([sys.executable, "-c", "pass"], stdout=subprocess.PIPE, text=True)
    git_ops._stop_process_tree(proc)
    assert all(os.path.isabs(cmd) for cmd in started) and len(started) == (os.name == "nt")
