"""Fixtures: real Git repositories in temporary folders."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

import pytest

from git_worktree_accel.hygiene import Entry, RepoReport, inspect_repo


class Repo:
    """A repository with one commit, an origin remote, and helpers to add worktrees."""

    def __init__(self, root: Path, name: str = "repo") -> None:
        self.root = root
        self.path = root / name
        self.origin = root / f"{name}-origin.git"
        self.git("init", "-q", "--bare", str(self.origin), cwd=root)
        self.git("init", "-q", str(self.path), cwd=root)
        (self.path / "app.txt").write_text("one\n", encoding="utf-8")
        (self.path / ".gitignore").write_text(".env\nnode_modules/\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "initial")
        self.git("remote", "add", "origin", str(self.origin))
        self.git("push", "-q", "-u", "origin", "main")
        self.git("remote", "set-head", "origin", "main")

    def git(self, *args: str, cwd: Path | None = None, check: bool = True) -> str:
        proc = subprocess.run(
            ["git", *args], cwd=cwd or self.path, capture_output=True, text=True, encoding="utf-8", check=False
        )
        if check and proc.returncode:
            raise AssertionError(f"git {args} failed: {proc.stderr}")
        return proc.stdout.strip()

    def add(self, name: str, *, detach: bool = False, path: Path | None = None) -> Path:
        target = path or self.root / name
        self.git("worktree", "add", "-q", *(["--detach"] if detach else ["-b", name]), str(target), "main")
        return target

    def commit(self, folder: Path, name: str = "work.txt", text: str = "work\n") -> str:
        (folder / name).write_text(text, encoding="utf-8")
        self.git("add", "-f", name, cwd=folder)
        self.git("commit", "-q", "-m", f"add {name}", cwd=folder)
        return self.git("rev-parse", "HEAD", cwd=folder)

    def report(self, **kwargs) -> RepoReport:
        return inspect_repo(self.path, **kwargs)

    def entry(self, name: str, **kwargs) -> Entry:
        """Return the report entry whose folder or branch is ``name``."""
        report = self.report(**kwargs)
        matches = [e for e in report.entries if name in (Path(e.path or "").name, e.branch)]
        assert len(matches) == 1, (matches, report.errors)
        return matches[0]


@pytest.fixture(autouse=True)
def isolated_git(tmp_path_factory, monkeypatch) -> None:
    for key in list(os.environ):
        if key.upper().startswith("GIT_"):
            monkeypatch.delenv(key)
    config = tmp_path_factory.mktemp("config") / "gitconfig"
    config.write_text(
        "[user]\n\tname = Test\n\temail = test@example.invalid\n[init]\n\tdefaultBranch = main\n"
        "[core]\n\tautocrlf = false\n[protocol \"file\"]\n\tallow = always\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)
