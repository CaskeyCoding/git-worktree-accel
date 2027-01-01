"""prune-orphans --remove-merged must not delete untracked or gitignored files without opt-in."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from git_worktree_accel import hygiene
from git_worktree_accel.cli import main

from .conftest import git_run, init_synthetic_repo


@pytest.fixture
def repo(tmp_path: Path, git_env_fixture: dict[str, str], monkeypatch) -> Path:
    for key, value in git_env_fixture.items():
        if key.startswith("GIT_"):
            monkeypatch.setenv(key, value)
    path = tmp_path / "repo"
    init_synthetic_repo(path, git_env_fixture, with_commit=True, with_origin=True)
    (path / ".gitignore").write_text(".env\nbuild/\n", encoding="utf-8")
    git_run(path, "add", ".gitignore", env=git_env_fixture)
    git_run(path, "commit", "-q", "-m", "ignore", env=git_env_fixture)
    git_run(path, "push", "-q", "origin", "main", env=git_env_fixture)
    return path


def _merged_worktree(repo: Path, name: str, env: dict[str, str]) -> Path:
    wt = repo.parent / name
    git_run(repo, "worktree", "add", "-b", name, str(wt), "HEAD", env=env)
    return wt


def _prune_json(capsys, repo: Path, *flags: str) -> tuple[int, dict[str, dict]]:
    capsys.readouterr()
    rc = main(["prune-orphans", str(repo), "--remove-merged", "--json", *flags])
    actions = json.loads(capsys.readouterr().out)["repos"][0]["actions"]
    return rc, {Path(a["target"]).name: a for a in actions}


def test_env_file_is_kept_and_other_worktrees_are_still_removed(repo, git_env_fixture, capsys) -> None:
    has_env = _merged_worktree(repo, "a-has-env", git_env_fixture)
    (has_env / ".env").write_text("TOKEN=demo\n", encoding="utf-8")
    plain = _merged_worktree(repo, "b-plain", git_env_fixture)

    rc, actions = _prune_json(capsys, repo, "--apply")

    assert (has_env / ".env").is_file()
    assert (has_env / ".env").read_text(encoding="utf-8") == "TOKEN=demo\n"
    assert not plain.exists()
    assert rc == 1
    assert actions["a-has-env"]["status"] == "refused"
    assert actions["a-has-env"]["executed"] is False
    assert actions["a-has-env"]["lost_file_count"] == 1
    assert actions["a-has-env"]["lost_files"] == [".env"]
    assert actions["b-plain"]["status"] == "done"


def test_dry_run_shows_the_same_list_as_apply(repo, git_env_fixture, capsys) -> None:
    wt = _merged_worktree(repo, "many", git_env_fixture)
    (wt / "build").mkdir()
    for idx in range(12):
        (wt / "build" / f"out{idx:02d}.txt").write_text("x", encoding="utf-8")
    expected = [f"build/out{idx:02d}.txt" for idx in range(10)]

    dry_rc, dry = _prune_json(capsys, repo)
    assert dry["many"]["status"] == "refused"
    assert dry["many"]["lost_file_count"] == 12
    assert dry["many"]["lost_files"] == expected
    assert dry_rc == 0

    assert main(["prune-orphans", str(repo), "--remove-merged"]) == 0
    dry_text = capsys.readouterr().out
    assert main(["prune-orphans", str(repo), "--remove-merged", "--apply"]) == 1
    apply_text = capsys.readouterr().out
    for text in (dry_text, apply_text):
        assert "12 untracked or ignored file(s) would be lost" in text
        assert all(path in text for path in expected)
        assert "out10.txt" not in text
        assert "and 2 more" in text
        assert "--include-ignored" in text
    assert len(list((wt / "build").iterdir())) == 12


def test_include_ignored_opts_in_but_untracked_work_is_still_kept(repo, git_env_fixture, capsys) -> None:
    ignored = _merged_worktree(repo, "ignored", git_env_fixture)
    (ignored / ".env").write_text("TOKEN=demo\n", encoding="utf-8")
    untracked = _merged_worktree(repo, "untracked", git_env_fixture)
    (untracked / ".env").write_text("TOKEN=demo\n", encoding="utf-8")
    (untracked / "notes.txt").write_text("wip\n", encoding="utf-8")

    rc, planned = _prune_json(capsys, repo, "--include-ignored")
    assert rc == 0
    assert planned["ignored"]["status"] == "planned"
    assert planned["ignored"]["lost_files"] == [".env"]
    assert ignored.exists()

    rc, done = _prune_json(capsys, repo, "--include-ignored", "--apply")
    assert rc == 0
    assert done["ignored"]["status"] == "done"
    assert not ignored.exists()
    assert "untracked" not in done
    assert (untracked / "notes.txt").is_file()


def test_untracked_files_hidden_by_git_config_are_kept(repo, git_env_fixture, capsys) -> None:
    git_run(repo, "config", "status.showUntrackedFiles", "no", env=git_env_fixture)
    wt = _merged_worktree(repo, "hidden", git_env_fixture)
    (wt / "notes.txt").write_text("wip\n", encoding="utf-8")

    _prune_json(capsys, repo, "--apply")
    assert (wt / "notes.txt").is_file()
    _prune_json(capsys, repo, "--apply", "--include-ignored")
    assert (wt / "notes.txt").is_file()


def test_unlistable_worktree_is_refused_even_with_opt_in(repo, git_env_fixture, capsys, monkeypatch) -> None:
    wt = _merged_worktree(repo, "unlistable", git_env_fixture)
    monkeypatch.setattr(hygiene, "list_untracked_files", lambda *a, **k: None, raising=False)

    rc, actions = _prune_json(capsys, repo, "--apply", "--include-ignored")
    assert wt.exists()
    assert rc == 1
    assert actions["unlistable"]["status"] == "refused"


def test_non_ascii_names_do_not_break_legacy_console_output() -> None:
    action = hygiene.PruneAction(
        kind="remove_worktree", target="wt", reason="merged", status="refused",
        lost_file_count=1, lost_files=["\u65e5\u672c\n.env"],
    )
    text = hygiene.format_prune_text([hygiene.RepoPruneReport(repo="r", dry_run=False, remove_merged=True, actions=[action])])
    text.encode("cp1252")
    assert "\\u65e5\\u672c\\n.env" in text
