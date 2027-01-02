"""End-to-end CLI tests for git-worktree-accel subcommands."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from git_worktree_accel.cli import HELP_EPILOG, main

from .conftest import git_run, init_synthetic_repo


def test_cli_audit_apply_doctor_prune_and_bench(
    tmp_path: Path,
    git_env_fixture: dict[str, str],
    monkeypatch,
    capsys,
) -> None:
    for k, v in git_env_fixture.items():
        if k.startswith("GIT_") or k in ("GCM_INTERACTIVE", "LC_ALL"):
            monkeypatch.setenv(k, v)

    repo = tmp_path / "cli-repo"
    init_synthetic_repo(repo, git_env_fixture, with_commit=True, with_origin=True, repack=True)

    # audit --json --defender-commands
    rc = main(["audit", str(repo), "--no-fsmonitor", "--defender-commands", "--json"])
    assert rc == 0
    audit_payload = json.loads(capsys.readouterr().out)
    assert audit_payload["schema"] == "git-worktree-accel.audit.v1"
    assert audit_payload["repos"][0]["status"] == "needs_tuning"
    assert audit_payload["defender_preview"]["print_only"] is True

    # apply --json
    rc = main(["apply", str(repo), "--no-fsmonitor", "--json"])
    assert rc == 0
    apply_payload = json.loads(capsys.readouterr().out)
    assert apply_payload["repos"][0]["status"] == "ok"

    # create an orphan worktree and inspect via doctor + prune-orphans --dry-run
    wt_orphan = tmp_path / "wt-orphan"
    git_run(repo, "worktree", "add", "-b", "feat/cli-orphan", str(wt_orphan), "HEAD", env=git_env_fixture)
    shutil.rmtree(wt_orphan)

    rc = main(["doctor", str(repo), "--json"])
    assert rc == 0
    doc_payload = json.loads(capsys.readouterr().out)
    assert doc_payload["read_only"] is True
    assert doc_payload["repos"][0]["prunable"] == 1

    rc = main(["prune-orphans", str(repo), "--dry-run", "--json"])
    assert rc == 0
    prune_dry = json.loads(capsys.readouterr().out)
    assert prune_dry["dry_run"] is True
    assert len(prune_dry["repos"][0]["actions"]) == 1

    rc = main(["prune-orphans", str(repo), "--apply", "--json"])
    assert rc == 0
    prune_applied = json.loads(capsys.readouterr().out)
    assert prune_applied["dry_run"] is False
    assert prune_applied["repos"][0]["actions"][0]["status"] == "done"

    # synthetic bench --json
    rc = main(["bench", "--files", "20", "--commits", "2", "--runs", "2", "--worktree-runs", "1", "--json"])
    assert rc == 0
    bench_payload = json.loads(capsys.readouterr().out)
    assert bench_payload["schema"] == "git-worktree-accel.bench.v1"
    assert bench_payload["cleanup_verified"] is True


def test_cli_help_epilog_strictly_on_help(
    tmp_path: Path,
    git_env_fixture: dict[str, str],
    monkeypatch,
    capsys,
) -> None:
    env = dict(os.environ)
    env["COLUMNS"] = "80"
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = src_dir if not env.get("PYTHONPATH") else f"{src_dir}{os.pathsep}{env['PYTHONPATH']}"
    help_proc = subprocess.run(
        [sys.executable, "-m", "git_worktree_accel", "--help"],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )
    assert help_proc.returncode == 0
    assert help_proc.stderr == ""
    assert HELP_EPILOG in help_proc.stdout.splitlines()

    for k, v in git_env_fixture.items():
        if k.startswith("GIT_") or k in ("GCM_INTERACTIVE", "LC_ALL"):
            monkeypatch.setenv(k, v)

    repo = tmp_path / "epilog-repo"
    init_synthetic_repo(repo, git_env_fixture, with_commit=True, with_origin=True, repack=True)

    for argv, is_json in (
        (["audit", str(repo), "--no-fsmonitor"], False),
        (["audit", str(repo), "--no-fsmonitor", "--json"], True),
        (["doctor", str(repo)], False),
        (["doctor", str(repo), "--json"], True),
        (["bench", "--files", "10", "--commits", "1", "--runs", "1", "--worktree-runs", "1"], False),
        (["bench", "--files", "10", "--commits", "1", "--runs", "1", "--worktree-runs", "1", "--json"], True),
    ):
        rc = main(argv)
        captured = capsys.readouterr()
        assert rc == 0
        assert captured.err == ""
        assert "Docs and updates" not in captured.out
        assert "bookmark releases" not in captured.out
        if is_json:
            payload = json.loads(captured.out)
            assert isinstance(payload, dict)
