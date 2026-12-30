"""Shared fixtures for synthetic temporary Git repository tests."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest


GIT = shutil.which("git")


def isolated_git_env(temp_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return a clean git environment isolated from host system/global gitconfig."""
    empty_cfg = temp_dir / "empty.gitconfig"
    if not empty_cfg.exists():
        empty_cfg.write_text("", encoding="utf-8")
    env = dict(os.environ)
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=str(empty_cfg),
        GIT_TERMINAL_PROMPT="0",
        GCM_INTERACTIVE="never",
        LC_ALL="C",
    )
    if extra:
        env.update(extra)
    return env


def git_run(repo: Path, *args: str, env: dict[str, str], check: bool = True) -> subprocess.CompletedProcess[str]:
    assert GIT is not None, "git must be installed on PATH"
    return subprocess.run(
        [GIT, "-C", str(repo), *args],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def init_synthetic_repo(
    repo: Path,
    env: dict[str, str],
    *,
    with_commit: bool = True,
    with_origin: bool = False,
    repack: bool = False,
) -> Path | None:
    """Create a synthetic repo (and optional bare origin remote) strictly inside tmp_path."""
    assert GIT is not None, "git must be installed on PATH"
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run([GIT, "init", "-q", "-b", "main", str(repo)], env=env, check=True)
    git_run(repo, "config", "user.name", "Test User", env=env)
    git_run(repo, "config", "user.email", "test@example.invalid", env=env)

    if with_commit:
        (repo / "README.txt").write_bytes(b"hello line 1\r\nhello line 2\r\n")
        git_run(repo, "add", "README.txt", env=env)
        git_run(repo, "commit", "-q", "-m", "initial commit", env=env)

    origin_dir: Path | None = None
    if with_origin:
        origin_dir = repo.parent / f"{repo.name}-origin.git"
        subprocess.run([GIT, "init", "-q", "--bare", "-b", "main", str(origin_dir)], env=env, check=True)
        git_run(repo, "remote", "add", "origin", str(origin_dir), env=env)
        if with_commit:
            git_run(repo, "push", "-q", "-u", "origin", "main", env=env)
            git_run(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main", env=env)

    if repack and with_commit:
        git_run(repo, "repack", "-ad", "-q", env=env)

    return origin_dir


@pytest.fixture
def git_env_fixture(tmp_path: Path) -> dict[str, str]:
    return isolated_git_env(tmp_path)
