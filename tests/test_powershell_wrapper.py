"""Tests for the optional Windows PowerShell wrapper script."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from .conftest import init_synthetic_repo

REPO_ROOT = Path(__file__).resolve().parents[1]
PS_SCRIPT = REPO_ROOT / "scripts" / "Invoke-GitWorktreeAccel.ps1"
POWERSHELL = shutil.which("powershell.exe") or shutil.which("pwsh")

BANNED_DESTRUCTIVE_PATTERNS = (
    "worktree prune",
    "git prune",
    "gc --prune",
    "git reset",
    "git clean",
    "git checkout",
)


def test_powershell_wrapper_static_safety() -> None:
    text = PS_SCRIPT.read_text(encoding="utf-8")
    lowered = text.lower()
    for banned in BANNED_DESTRUCTIVE_PATTERNS:
        assert banned not in lowered, f"Banned destructive pattern found: {banned}"
    # Defender preview must only print commands, never execute Add-MpPreference directly.
    for line in text.splitlines():
        stripped = line.strip()
        if "Add-MpPreference" in stripped:
            assert stripped.startswith("$commands.Add(") or stripped.startswith("#")


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell not available")
def test_powershell_wrapper_audit_apply_defender_and_benchmark(
    tmp_path: Path, git_env_fixture: dict[str, str]
) -> None:
    assert POWERSHELL is not None
    bench_temp = tmp_path / "ps-temp"
    bench_temp.mkdir()
    env = dict(git_env_fixture)
    env["TEMP"] = str(bench_temp)
    env["TMP"] = str(bench_temp)

    repo = tmp_path / "ps-repo"
    init_synthetic_repo(repo, env, with_commit=True, repack=True)
    receipt_path = tmp_path / "ps-receipt.json"

    # Audit only
    audit_proc = subprocess.run(
        [
            POWERSHELL,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(PS_SCRIPT),
            "-Repos",
            str(repo),
            "-AuditOnly",
            "-NoFsmonitor",
            "-DefenderCommands",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert audit_proc.returncode == 0, audit_proc.stderr + audit_proc.stdout
    audit_data = json.loads(audit_proc.stdout)
    assert audit_data["audit_only"] is True
    assert audit_data["repos"][0]["status"] == "needs_tuning"
    assert audit_data["defender_preview"]["print_only"] is True

    # Apply + Benchmark + Receipt
    apply_proc = subprocess.run(
        [
            POWERSHELL,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(PS_SCRIPT),
            "-Repos",
            str(repo),
            "-NoFsmonitor",
            "-Benchmark",
            "-ReceiptPath",
            str(receipt_path),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert apply_proc.returncode == 0, apply_proc.stderr + apply_proc.stdout
    assert receipt_path.is_file()
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["repos"][0]["status"] == "ok"
    assert receipt["repos"][0]["commit_graph_exists"] is True
    assert receipt["repos"][0]["multi_pack_index_exists"] is True
    assert receipt["benchmark"]["status"] == "ok"
    assert receipt["benchmark"]["cleanup_verified"] is True
    assert not os.path.exists(receipt["benchmark"]["worktree_path"])


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell not available")
def test_receipt_is_not_overwritten_without_force(tmp_path: Path, git_env_fixture: dict[str, str]) -> None:
    assert POWERSHELL is not None
    repo = tmp_path / "ps-repo"
    init_synthetic_repo(repo, git_env_fixture, with_commit=True)
    receipt = tmp_path / "existing.json"
    receipt.write_text("mine", encoding="utf-8")
    cmd = [
        POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(PS_SCRIPT),
        "-Repos", str(repo), "-NoFsmonitor", "-ReceiptPath", str(receipt),
    ]

    refused = subprocess.run(cmd, env=git_env_fixture, capture_output=True, text=True, timeout=60)
    assert receipt.read_text(encoding="utf-8") == "mine"
    assert refused.returncode == 1
    assert "-Force" in refused.stderr
    gc_auto = subprocess.run(
        ["git", "-C", str(repo), "config", "--local", "--get", "gc.auto"],
        env=git_env_fixture, capture_output=True, text=True,
    )
    assert gc_auto.stdout == ""  # refused before changing anything

    forced = subprocess.run([*cmd, "-Force"], env=git_env_fixture, capture_output=True, text=True, timeout=60)
    assert forced.returncode == 0, forced.stderr
    assert json.loads(receipt.read_text(encoding="utf-8"))["repos"][0]["status"] == "ok"
