"""Output: reports, printed commands, encodings and errors."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

from git_worktree_accel import git_ops
from git_worktree_accel.agents import infer_agent_hint, parse_orca_active_worktrees
from git_worktree_accel.cli import main
from git_worktree_accel.hygiene import format_report_text
from git_worktree_accel.shell import quote
from git_worktree_accel.tuning import TUNING_PROFILE, build_defender_commands

from .conftest import Repo

SOURCE = Path(git_ops.__file__).resolve().parents[1]


def find_shells() -> dict[str, str]:
    """Shells the printed commands are meant for. Off Windows the quoting is for POSIX shells."""
    if os.name != "nt":
        return {name: path for name in ("bash", "sh") if (path := shutil.which(name))}
    found = {name: path for name in ("pwsh", "powershell.exe") if (path := shutil.which(name))}
    # Plain "bash" can be the WSL launcher in System32, so take the one that ships with Git.
    exec_path = subprocess.run(["git", "--exec-path"], capture_output=True, text=True, check=True).stdout.strip()
    for name in ("bash", "sh"):
        path = Path(exec_path).parents[2] / "bin" / f"{name}.exe"
        if path.is_file():
            found[name] = str(path)
    return found


SHELLS = find_shells()


def test_a_posix_shell_was_found() -> None:
    assert "bash" in SHELLS  # without it the paste tests below would be skipped in silence


def run_cli(*args: str, **env: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-m", "git_worktree_accel", *args],
        env={**os.environ, "PYTHONPATH": str(SOURCE), **env},
        capture_output=True,
        check=False,
    )


def run_in_shell(shell: str, command: str) -> subprocess.CompletedProcess[str]:
    flags = ["-c"] if shell in ("bash", "sh") else ["-NoProfile", "-NonInteractive", "-Command"]
    return subprocess.run([SHELLS[shell], *flags, command], capture_output=True, text=True, check=False)


def test_report_lists_judgement_reason_and_commands(repo: Repo, capsys) -> None:
    repo.add("done")
    (repo.add("dirty") / "notes.txt").write_text("x\n", encoding="utf-8")
    assert main(["doctor", str(repo.path)]) == 0
    text = capsys.readouterr().out
    assert "nothing was changed" in text
    assert "Safe to remove: 1 of 2" in text
    safe, kept = text.split("  SAFE worktree ")[1].split("  KEEP worktree ")
    assert "why: merged into origin/main" in safe and "to remove it:" in safe and " worktree remove " in safe
    assert "1 changed, staged or untracked path(s)" in kept and "notes.txt" in kept
    assert " status --ignored" in kept and "remove" not in kept


def test_prune_orphans_prints_the_same_report(repo: Repo, capsys) -> None:
    repo.add("done")
    main(["doctor", str(repo.path), "--json"])
    doctor = capsys.readouterr().out
    main(["prune-orphans", str(repo.path), "--json"])
    assert capsys.readouterr().out == doctor
    assert json.loads(doctor)["report_only"] is True


def test_report_from_a_linked_worktree_names_the_main_checkout(repo: Repo, capsys) -> None:
    wt = repo.add("done")
    main(["doctor", str(wt), "--json"])
    report = json.loads(capsys.readouterr().out)["repos"][0]
    assert Path(report["path"]) == repo.path
    assert [Path(e["path"]) for e in report["entries"]] == [wt]


def test_only_the_first_ten_paths_are_listed(repo: Repo, capsys) -> None:
    wt = repo.add("many")
    for idx in range(12):
        (wt / f"n{idx:02d}.txt").write_text("x", encoding="utf-8")
    main(["doctor", str(repo.path)])
    text = capsys.readouterr().out
    assert "n09.txt" in text and "n10.txt" not in text and "... and 2 more" in text


# --- printed commands ----------------------------------------------------------


@pytest.mark.parametrize("shell", SHELLS)
def test_printed_commands_paste_and_work(repo: Repo, shell: str) -> None:
    """Run what the report prints for a path with spaces. Git removes exactly that entry."""
    wt = repo.add("with-space", path=repo.root / "my work (1) & more")
    entry = repo.entry("with-space")
    assert entry.safe
    for command in entry.commands:
        assert "--force" not in command and " -D " not in command
        proc = run_in_shell(shell, command)
        assert proc.returncode == 0, (command, proc.stderr)
    assert not wt.exists()
    assert repo.git("branch", "--list", "with-space") == ""


NAMES = ["plain", "two words", "it's", "a$HOME", "a`b", "$(echo x)", "a;b", "a&b", "a,b", "@x", "%PATH%", "x!y", "{a}", "#1"]


@pytest.mark.parametrize("shell", SHELLS)
def test_quoted_names_reach_git_unchanged(shell: str) -> None:
    windows = os.name == "nt"
    for name in NAMES + ([] if windows else ['a"b', "it's $HOME"]):
        proc = run_in_shell(shell, f"git rev-parse --sq-quote {quote(name)}")
        expected = subprocess.run(
            ["git", "rev-parse", "--sq-quote", name], capture_output=True, text=True, check=True
        ).stdout
        assert proc.stdout == expected, (shell, name, proc.stderr)


def test_windows_quoting_handles_typographic_quotes() -> None:
    assert quote("a\u201cb", windows=True) == "'a\u201cb'"
    assert quote("a\u2019b$c", windows=True) == "'a\u2019\u2019b$c'"


# --- names outside ASCII ---------------------------------------------------------

ODD = "caf\u00e9-\u65e5\u672c-\U0001f680"


@pytest.mark.parametrize("encoding", ["cp1252", "cp437", "ascii", "utf-8"])
def test_non_ascii_paths_print_on_any_console(repo: Repo, encoding: str) -> None:
    wt = repo.add("odd", path=repo.root / ODD)
    (wt / f"{ODD}.txt").write_text("x", encoding="utf-8")
    repo.git("branch", ODD)
    for command in ("doctor", "audit"):
        proc = run_cli(command, str(repo.path), PYTHONIOENCODING=encoding, PYTHONUTF8="0")
        assert proc.returncode == 0, proc.stderr
        assert b"Traceback" not in proc.stderr
    proc = run_cli("doctor", str(wt), "--defender-commands", PYTHONIOENCODING=encoding)
    assert b"Traceback" not in proc.stderr


def test_a_command_that_cannot_be_shown_is_replaced_by_a_note(repo: Repo) -> None:
    repo.add("odd", path=repo.root / ODD)
    report = repo.report()
    narrow = format_report_text([report], encoding="cp1252")
    assert "cannot show the command" in narrow and " worktree remove " not in narrow
    assert f'worktree remove "{report.entries[0].path}"' in format_report_text([report]).replace("'", '"')


@pytest.mark.parametrize("shell", [s for s in SHELLS if s in ("bash", "pwsh")])
def test_non_ascii_command_works_when_pasted(repo: Repo, shell: str) -> None:
    wt = repo.add("odd", path=repo.root / ODD)
    assert run_in_shell(shell, repo.entry("odd").commands[0]).returncode == 0
    assert not wt.exists()


# --- errors ------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["doctor", "audit"])
def test_unusable_path_is_an_error(tmp_path: Path, capsys, command: str) -> None:
    for path in (tmp_path, tmp_path / "missing"):
        assert main([command, str(path)]) == 1
        assert "Error: " in capsys.readouterr().out


@pytest.mark.parametrize("command", ["doctor", "audit"])
def test_timeout_is_reported(repo: Repo, capsys, command: str) -> None:
    repo.add("done")
    assert main([command, str(repo.path), "--git-timeout", "0.0001"]) == 1
    text = capsys.readouterr().out
    assert "timed out" in text and "SAFE" not in text


def test_timeout_stops_git_promptly(monkeypatch) -> None:
    """A fake Git that starts a slow child must not keep the tool waiting."""
    monkeypatch.setattr(git_ops, "READ_ONLY_COMMANDS", (("-c",),))
    real = subprocess.Popen
    script = "import time; time.sleep(90)"
    if os.name == "nt":
        script = "import subprocess, sys; subprocess.run([sys.executable, '-c', 'import time; time.sleep(90)'])"
    monkeypatch.setattr(git_ops.subprocess, "Popen", lambda cmd, **kw: real([sys.executable, "-c", script], **kw)
                        if "-c" in cmd else real(cmd, **kw))  # fmt: skip
    git_ops.set_git_timeout(3)
    try:
        started = time.monotonic()
        with pytest.raises(git_ops.GitError, match="timed out"):
            git_ops.run_git(".", ["-c"])
        assert time.monotonic() - started < 45
    finally:
        git_ops.set_git_timeout(git_ops.DEFAULT_TIMEOUT)


# --- audit ----------------------------------------------------------------------


def test_audit_prints_commands_that_make_the_settings_match(repo: Repo, capsys) -> None:
    repo.git("repack", "-adq")
    assert main(["audit", str(repo.path), "--json"]) == 0
    before = json.loads(capsys.readouterr().out)["repos"][0]
    assert before["status"] == "needs_tuning"
    assert len([c for c in before["commands"] if " config --local " in c]) == len(TUNING_PROFILE)
    shell = next(s for s in SHELLS if s in ("bash", "sh"))
    for command in before["commands"]:
        assert run_in_shell(shell, command).returncode == 0, command
    main(["audit", str(repo.path), "--json"])
    after = json.loads(capsys.readouterr().out)["repos"][0]
    assert (after["status"], after["commands"]) == ("tuned", [])
    repo.git("fsmonitor--daemon", "stop", check=False)


def test_defender_commands_are_quoted(tmp_path: Path) -> None:
    preview = build_defender_commands([tmp_path / "dev's-repo"])
    assert preview.print_only is True
    assert "dev''s-repo'" in preview.commands[0]
    assert "Add-MpPreference -ExclusionProcess 'git.exe'" in preview.commands


# --- agents ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "branch", "agent"),
    [
        ("/w/repo/.claude/worktrees/x", "x", "claude-code"),
        ("/w/repo/.codex/worktrees/x", "x", "codex"),
        ("/w/repo/.cursor/worktrees/x", "x", "cursor"),
        ("/w/orca/workspaces/repo/x", "x", "orca"),
        ("/w/x", "codex/x", "codex"),
        ("/w/x", "feature", "git-worktree"),
    ],
)
def test_agent_hint(path: str, branch: str, agent: str) -> None:
    assert infer_agent_hint(path, branch) == agent


def test_orca_sessions_are_read_and_archived_ones_ignored(tmp_path: Path) -> None:
    rows = [
        {"path": str(tmp_path / "a"), "status": "active", "liveTerminalCount": 1},
        {"path": str(tmp_path / "b"), "status": "active", "isArchived": True},
        {"path": str(tmp_path / "c"), "status": "inactive"},
    ]
    assert list(parse_orca_active_worktrees({"result": {"worktrees": rows}})) == [git_ops.norm_path(tmp_path / "a")]


def test_root_finds_main_checkouts_only(repo: Repo, capsys) -> None:
    repo.add("linked")
    assert main(["doctor", "--root", str(repo.root), "--json"]) == 0
    assert [Path(r["path"]) for r in json.loads(capsys.readouterr().out)["repos"]] == [repo.path]
