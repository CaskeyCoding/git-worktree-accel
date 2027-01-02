"""Each rule that stops an entry from being called safe has a test that names its reason.

Every test starts from a worktree or branch that is safe, changes one fact, and
expects the matching reason. Deleting the rule removes the reason, so the test fails.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest

from git_worktree_accel import hygiene
from git_worktree_accel.git_ops import GitError
from git_worktree_accel.shell import is_safe_name

from .conftest import Repo


def assert_kept(entry, code: str) -> None:
    assert code in {b.code for b in entry.blockers}, entry
    assert entry.safe is False
    for command in entry.commands:
        assert " remove " not in command and " -d " not in command and "prune" not in command


def codes(entry) -> set[str]:
    return {b.code for b in entry.blockers}


# --- what is safe -----------------------------------------------------------


def test_merged_clean_worktree_is_safe(repo: Repo) -> None:
    wt = repo.add("done")
    repo.commit(wt)
    repo.git("merge", "-q", "--no-ff", "-m", "merge", "done")
    repo.git("push", "-q")
    entry = repo.entry("done")
    assert entry.safe, entry
    assert len(entry.commands) == 2
    assert " worktree remove " in entry.commands[0]
    assert entry.commands[1].endswith(" branch -d done")


def test_a_new_clean_worktree_carries_a_caution(repo: Repo) -> None:
    repo.add("new")
    entry = repo.entry("new")
    assert entry.safe
    assert "check that no agent is using it" in entry.reason and "just started" in entry.reason


@pytest.mark.parametrize("commits", [1, 3])
def test_squash_merged_worktree_is_safe_and_its_branch_is_kept(repo: Repo, commits: int) -> None:
    wt = repo.add("squashed")
    for idx in range(commits):
        repo.commit(wt, text=f"version {idx}\n")
    repo.git("rm", "-q", "app.txt", cwd=wt)
    repo.git("commit", "-q", "-m", "remove app", cwd=wt)
    repo.commit(repo.path, "other.txt")
    repo.git("merge", "-q", "--squash", "squashed")
    repo.git("commit", "-q", "-m", "squash")
    repo.commit(repo.path, "work.txt", "changed again later\n")
    repo.git("push", "-q")
    entry = repo.entry("squashed")
    assert entry.safe, entry
    assert len(entry.commands) == 1 and " worktree remove " in entry.commands[0]
    assert "the branch is kept" in entry.reason


def test_merged_branch_without_a_worktree_is_safe(repo: Repo) -> None:
    repo.git("branch", "old")
    entry = repo.entry("old")
    assert entry.safe, entry
    assert entry.kind == "branch"
    assert [c.split(" branch ")[1] for c in entry.commands] == ["-d old"]


def test_sparse_checkout_does_not_count_as_hidden_edits(repo: Repo) -> None:
    wt = repo.add("sparse")
    repo.git("update-index", "--skip-worktree", "app.txt", cwd=wt)
    (wt / "app.txt").unlink()
    assert repo.entry("sparse").safe


# --- rule 3a: nested repositories and submodules -----------------------------


@pytest.mark.parametrize("where", ["node_modules/a/b/c/d/pkg", "node_modules/pkg", "vendor"])
def test_nested_repository_is_kept(repo: Repo, where: str) -> None:
    wt = repo.add("nested")
    (wt / where).mkdir(parents=True)
    repo.git("init", "-q", cwd=wt / where)
    entry = repo.entry("nested")
    assert_kept(entry, "nested-repository")
    paths = next(b.paths for b in entry.blockers if b.code == "nested-repository")
    assert [p.replace("\\", "/") for p in paths] == [where]


def test_nested_bare_repository_is_kept(repo: Repo) -> None:
    wt = repo.add("nested-bare")
    (wt / "node_modules").mkdir()
    repo.git("init", "-q", "--bare", "store", cwd=wt / "node_modules")
    assert_kept(repo.entry("nested-bare"), "nested-repository")


def test_nested_worktree_is_kept(repo: Repo) -> None:
    outer = repo.add("outer")
    repo.add("inner", path=outer / "node_modules" / "inner")
    assert_kept(repo.entry("outer"), "nested-repository")


def _add_submodule(repo: Repo, wt: Path) -> Path:
    Repo(repo.root, "lib")
    repo.git("submodule", "add", "-q", str(repo.root / "lib-origin.git"), "lib", cwd=wt)
    repo.git("commit", "-q", "-m", "add submodule", cwd=wt)
    repo.git("push", "-q", "origin", "HEAD:main", cwd=wt)
    return wt / "lib"


def test_submodule_is_kept(repo: Repo) -> None:
    _add_submodule(repo, repo.add("with-sub"))
    entry = repo.entry("with-sub")
    assert_kept(entry, "submodule")
    assert "not-merged" not in codes(entry)


def test_submodule_that_was_never_initialised_is_kept(repo: Repo) -> None:
    _add_submodule(repo, repo.add("with-sub"))
    repo.git("worktree", "add", "-q", "-b", "plain", str(repo.root / "plain"), "origin/main")
    assert codes(repo.entry("plain")) == {"submodule"}


def test_submodule_with_unpushed_commit_is_kept(repo: Repo) -> None:
    sub = _add_submodule(repo, repo.add("with-sub"))
    repo.commit(sub, "unpushed.txt")
    assert_kept(repo.entry("with-sub"), "submodule")


def test_submodule_repository_left_after_deinit_is_kept(repo: Repo) -> None:
    """After ``git rm`` the commits remain only in the worktree's private Git folder."""
    wt = repo.add("had-sub")
    sub = _add_submodule(repo, wt)
    repo.commit(sub, "unpushed.txt")
    repo.git("rm", "-q", "-f", "lib", cwd=wt)
    repo.git("commit", "-q", "-m", "remove submodule", cwd=wt)
    repo.git("push", "-q", "origin", "HEAD:main", cwd=wt)
    entry = repo.entry("had-sub")
    assert codes(entry) == {"submodule"}


# --- rule 3b: files and stashes ----------------------------------------------


def _modify(repo: Repo, wt: Path) -> None:
    (wt / "app.txt").write_text("edit\n", encoding="utf-8")


def _stage(repo: Repo, wt: Path) -> None:
    (wt / "new.txt").write_text("new\n", encoding="utf-8")
    repo.git("add", "new.txt", cwd=wt)


def _untracked(repo: Repo, wt: Path) -> None:
    (wt / "notes.txt").write_text("notes\n", encoding="utf-8")


def _untracked_hidden_by_config(repo: Repo, wt: Path) -> None:
    repo.git("config", "status.showUntrackedFiles", "no")
    _untracked(repo, wt)


def _deleted(repo: Repo, wt: Path) -> None:
    (wt / "app.txt").unlink()


@pytest.mark.parametrize("change", [_modify, _stage, _untracked, _untracked_hidden_by_config, _deleted])
def test_changed_staged_or_untracked_files_are_kept(repo: Repo, change) -> None:
    wt = repo.add("dirty")
    change(repo, wt)
    assert codes(repo.entry("dirty")) == {"changes"}


def test_staged_submodule_removal_is_kept(repo: Repo) -> None:
    """The submodule was never initialised here, and after the removal the index has no trace of it."""
    _add_submodule(repo, repo.add("with-sub"))
    wt = repo.root / "plain"
    repo.git("worktree", "add", "-q", "-b", "plain", str(wt), "origin/main")
    repo.git("config", "submodule.lib.ignore", "all")  # must not hide the removal
    repo.git("rm", "-q", "--cached", "lib", cwd=wt)
    entry = repo.entry("plain")
    assert codes(entry) == {"changes"}
    assert entry.blockers[0].paths == ["lib"]


def test_staged_changes_that_the_folder_hides_are_kept(repo: Repo) -> None:
    repo.git("config", "diff.ignoreSubmodules", "all")
    wt = repo.add("pointer")
    repo.git("update-index", "--add", "--cacheinfo", f"160000,{repo.git('rev-parse', 'main')},sub", cwd=wt)
    repo.git("config", "core.fileMode", "false")
    repo.git("update-index", "--chmod=+x", "app.txt", cwd=wt)
    entry = repo.entry("pointer")
    assert_kept(entry, "changes")
    assert entry.blockers[0].paths == ["app.txt", "sub"]


def test_split_index_is_kept_without_reading_it(repo: Repo) -> None:
    repo.git("update-index", "--split-index", cwd=repo.add("split"))
    assert codes(repo.entry("split")) == {"split-index"}


def test_ignored_files_are_kept_and_listed(repo: Repo) -> None:
    wt = repo.add("has-env")
    (wt / ".env").write_text("TOKEN=demo\n", encoding="utf-8")
    entry = repo.entry("has-env")
    assert codes(entry) == {"ignored-files"}
    assert entry.blockers[0].paths == [".env"]


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_edits_hidden_from_git_status_are_kept(repo: Repo, flag: str) -> None:
    wt = repo.add("hidden")
    repo.git("update-index", flag, "app.txt", cwd=wt)
    _modify(repo, wt)
    assert codes(repo.entry("hidden")) == {"hidden-edits"}


def _rename(repo: Repo, wt: Path) -> None:
    repo.git("branch", "-m", "stashed", "renamed")


def _switch(repo: Repo, wt: Path) -> None:
    repo.git("switch", "-q", "-c", "elsewhere", cwd=wt)


def _lose_the_log(repo: Repo, wt: Path) -> None:
    (repo.path / ".git" / "logs" / "refs" / "stash").unlink()


def _name_another_branch(repo: Repo, wt: Path) -> None:
    sha = repo.git("rev-parse", "stash")
    repo.git("stash", "drop", "-q")
    repo.git("stash", "store", "-m", "On main: custom", sha)


@pytest.mark.parametrize("then", [None, _rename, _switch, _lose_the_log, _name_another_branch])
def test_any_stash_keeps_every_entry(repo: Repo, then) -> None:
    """Git does not record which worktree made a stash, so ownership is never guessed."""
    wt = repo.add("stashed")
    repo.git("branch", "other")
    _modify(repo, wt)
    repo.git("stash", "-q", cwd=wt)
    if then:
        then(repo, wt)
    entries = repo.report().entries
    assert len(entries) >= 2
    for entry in entries:
        assert codes(entry) == {"stash"}
        assert "1 stash(es), and Git does not record which worktree" in entry.reason


@pytest.mark.parametrize("name", ["MERGE_AUTOSTASH", "rebase-merge/autostash", "rebase-apply/autostash"])
def test_autostash_is_kept(repo: Repo, name: str) -> None:
    wt = repo.add("auto")
    target = Path(repo.git("rev-parse", "--absolute-git-dir", cwd=wt)) / name
    target.parent.mkdir(exist_ok=True)
    target.write_text("0" * 40 + "\n", encoding="utf-8")
    assert_kept(repo.entry("auto"), "stash")


def test_real_autostash_from_a_stopped_rebase_is_kept(repo: Repo) -> None:
    wt = repo.add("rebasing")
    repo.commit(wt, "app.txt", "branch side\n")
    repo.commit(repo.path, "app.txt", "main side\n")
    (wt / ".gitignore").write_text("edited\n", encoding="utf-8")
    repo.git("rebase", "--autostash", "main", cwd=wt, check=False)
    entry = next(e for e in repo.report().entries if e.kind == "worktree")
    assert_kept(entry, "stash")
    assert_kept(entry, "in-progress")


# --- rule 3c: unfinished operations ------------------------------------------


def _conflict(repo: Repo, wt: Path) -> None:
    repo.commit(wt, "app.txt", "branch side\n")
    repo.commit(repo.path, "app.txt", "main side\n")


@pytest.mark.parametrize("operation", ["rebase", "merge", "cherry-pick", "revert"])
def test_stopped_operation_is_kept(repo: Repo, operation: str) -> None:
    wt = repo.add("busy")
    _conflict(repo, wt)
    if operation == "revert":
        repo.commit(wt, "app.txt", "third\n")
        repo.git("revert", "--no-edit", "HEAD~1", cwd=wt, check=False)
    else:
        repo.git(operation, "main", cwd=wt, check=False)
    entry = next(e for e in repo.report().entries if e.kind == "worktree")
    assert_kept(entry, "in-progress")
    assert operation in next(b.text for b in entry.blockers if b.code == "in-progress")


def test_bisect_in_a_clean_worktree_is_kept(repo: Repo) -> None:
    wt = repo.add("bisecting")
    repo.git("bisect", "start", cwd=wt)
    assert codes(repo.entry("bisecting")) == {"in-progress"}


def test_branch_that_a_rebase_will_return_to_is_kept(repo: Repo) -> None:
    repo.commit(repo.path, "second.txt")
    repo.git("push", "-q")
    wt = repo.add("rebasing")
    repo.git("rebase", "-q", "--exec", "false", "HEAD~1", cwd=wt, check=False)
    branches = [e for e in repo.report().entries if e.kind == "branch"]
    assert [(e.branch, codes(e)) for e in branches] == [("rebasing", {"in-progress"})]


def test_branch_under_bisect_is_kept(repo: Repo) -> None:
    """During a bisect the worktree is detached, so its branch is listed alone."""
    for idx in range(4):
        repo.commit(repo.path, f"{idx}.txt")
    repo.git("push", "-q")
    wt = repo.add("hunted")
    repo.git("bisect", "start", "HEAD", "HEAD~3", cwd=wt)
    branches = [e for e in repo.report().entries if e.kind == "branch"]
    assert [(e.branch, codes(e)) for e in branches] == [("hunted", {"in-progress"})]


def test_lower_branch_of_a_stacked_rebase_is_kept(repo: Repo, monkeypatch) -> None:
    wt = repo.add("low")
    repo.commit(wt, "low.txt")
    repo.git("switch", "-q", "-c", "top", cwd=wt)
    repo.commit(wt, "top.txt")
    repo.git("merge", "-q", "--ff-only", "top")
    repo.git("push", "-q")
    monkeypatch.setenv("GIT_SEQUENCE_EDITOR", "sed -i.bak '1i\\\nbreak\n'")
    repo.git("rebase", "-q", "-i", "--update-refs", "HEAD~2", cwd=wt)
    branches = {e.branch: codes(e) for e in repo.report().entries if e.kind == "branch"}
    assert branches == {"low": {"in-progress"}, "top": {"in-progress"}}


def test_unfinished_notes_merge_is_kept(repo: Repo) -> None:
    wt = repo.add("noting")
    repo.git("notes", "add", "-m", "a")
    repo.git("notes", "--ref", "other", "add", "-m", "b")
    repo.git("notes", "merge", "other", cwd=wt, check=False)
    assert codes(repo.entry("noting")) == {"in-progress"}


def test_refs_that_exist_only_in_the_worktree_are_kept(repo: Repo) -> None:
    wt = repo.add("private")
    sha = repo.commit(wt)
    repo.git("update-ref", "refs/worktree/keep", sha, cwd=wt)
    repo.git("reset", "-q", "--hard", "main", cwd=wt)
    assert codes(repo.entry("private")) == {"private-refs", "lost-commits"}


# --- rule 3d: detached commits ------------------------------------------------


def test_detached_commit_on_no_branch_or_remote_is_kept(repo: Repo) -> None:
    wt = repo.add("loose", detach=True)
    sha = repo.commit(wt)
    entry = repo.entry("loose")
    assert_kept(entry, "unsaved-commit")
    assert f" branch rescue-{sha[:12]} {sha}" in entry.commands[0]


def test_detached_commit_held_only_by_a_tag_is_kept(repo: Repo) -> None:
    """Even when the same change has landed, a tag alone does not count as a branch or remote."""
    wt = repo.add("loose", detach=True)
    repo.git("tag", "keepsake", repo.commit(wt))
    repo.git("commit", "-q", "--allow-empty", "-m", "other work")
    repo.git("merge", "-q", "--squash", "keepsake")
    repo.git("commit", "-q", "-m", "squash")
    repo.git("push", "-q", "origin", "main")
    assert codes(repo.entry("loose")) == {"unsaved-commit"}


def test_detached_commit_on_another_branch_is_not_called_unsaved(repo: Repo) -> None:
    wt = repo.add("loose", detach=True)
    repo.git("branch", "saved", repo.commit(wt))
    assert codes(repo.entry("loose")) == {"not-merged"}


def test_deleted_folder_with_the_only_copy_of_a_commit_is_kept(repo: Repo) -> None:
    wt = repo.add("loose", detach=True)
    sha = repo.commit(wt)
    shutil.rmtree(wt)
    entry = repo.entry("loose")
    assert {"moved-or-missing", "unsaved-commit"} <= codes(entry)
    assert sha in entry.commands[0]


# --- commits that only a log remembers -----------------------------------------


def _switch_away(repo: Repo, wt: Path) -> str:
    repo.git("switch", "-q", "--detach", cwd=wt)
    sha = repo.commit(wt, "lost.txt")
    repo.git("switch", "-q", "feat", cwd=wt)
    return sha


def _reset(repo: Repo, wt: Path) -> str:
    sha = repo.commit(wt, "lost.txt")
    repo.git("reset", "-q", "--hard", "origin/main", cwd=wt)
    return sha


def _amend(repo: Repo, wt: Path) -> str:
    sha = repo.commit(wt, "lost.txt")
    repo.git("commit", "-q", "--amend", "-m", "amended", cwd=wt)
    repo.git("merge", "-q", "--ff-only", "feat")
    repo.git("push", "-q")
    return sha


def _fetch_elsewhere(repo: Repo, wt: Path) -> str:
    other = Repo(repo.root, "other")
    sha = other.commit(other.path, "theirs.txt")
    repo.git("fetch", "-q", str(other.path), "HEAD", cwd=wt)
    return sha


@pytest.mark.parametrize("lose", [_switch_away, _reset, _amend, _fetch_elsewhere])
def test_commit_that_only_the_worktree_log_holds_is_kept(repo: Repo, lose) -> None:
    sha = lose(repo, repo.add("feat"))
    entry = repo.entry("feat")
    assert codes(entry) == {"lost-commits"}
    assert sha in entry.blockers[0].paths
    assert sha in entry.commands[0]


def test_commit_that_only_the_branch_log_holds_is_kept(repo: Repo) -> None:
    wt = repo.add("work")
    sha = repo.commit(wt, "lost.txt")
    repo.git("branch", "moved", "work")
    repo.git("branch", "-f", "moved", "main")
    repo.git("worktree", "remove", str(wt))
    repo.git("branch", "-D", "work")
    entry = repo.entry("moved")
    assert codes(entry) == {"lost-commits"}
    assert entry.blockers[0].paths == [sha]


def test_earlier_commit_on_another_branch_is_not_lost(repo: Repo) -> None:
    wt = repo.add("feat")
    repo.git("branch", "saved", repo.commit(wt))
    repo.git("reset", "-q", "--hard", "origin/main", cwd=wt)
    assert repo.entry("feat").safe


def test_printed_commands_lose_no_commit(repo: Repo) -> None:
    """Run every command printed under SAFE, then ask Git which commits became unreachable."""
    for name in ("merged", "squashed", "reset"):
        repo.commit(repo.add(name), f"{name}.txt")
    repo.git("reset", "-q", "--hard", "main", cwd=repo.root / "reset")
    repo.git("merge", "-q", "--no-ff", "-m", "merge", "merged")
    repo.git("merge", "-q", "--squash", "squashed")
    repo.git("commit", "-q", "-m", "squash")
    repo.git("push", "-q")
    before = repo.git("fsck", "--unreachable", "--no-reflogs")
    entries = repo.report().entries
    assert {e.branch: e.safe for e in entries} == {"merged": True, "squashed": True, "reset": False}
    for entry in entries:
        if entry.safe:
            repo.git("worktree", "remove", entry.path)
            if entry.merged_as == "ancestor":
                repo.git("branch", "-d", entry.branch)
    assert repo.git("fsck", "--unreachable", "--no-reflogs") == before


# --- the remote must confirm ------------------------------------------------------


def _offline(repo: Repo) -> None:
    repo.git("remote", "set-url", "origin", str(repo.root / "nowhere.git"))


def _unconfigured(repo: Repo) -> None:
    repo.git("config", "--remove-section", "remote.origin")


# These change the remote itself. A push could update the local copy of its refs too.
def _main_moved_on(repo: Repo) -> None:
    new = repo.git("commit-tree", "-p", "main", "-m", "someone else", "main^{tree}", cwd=repo.origin)
    repo.git("update-ref", "refs/heads/main", new, cwd=repo.origin)


def _main_rewound(repo: Repo) -> None:
    repo.git("update-ref", "refs/heads/main", "main~1", cwd=repo.origin)


def _default_renamed(repo: Repo) -> None:
    repo.git("update-ref", "refs/heads/trunk", "main~1", cwd=repo.origin)
    repo.git("symbolic-ref", "HEAD", "refs/heads/trunk", cwd=repo.origin)
    repo.git("update-ref", "-d", "refs/heads/main", cwd=repo.origin)


def _no_default(repo: Repo) -> None:
    repo.git("symbolic-ref", "HEAD", "refs/heads/missing", cwd=repo.origin)


@pytest.mark.parametrize(
    "change", [_offline, _unconfigured, _main_moved_on, _main_rewound, _default_renamed, _no_default]
)
def test_nothing_is_safe_unless_the_remote_confirms_it(repo: Repo, change) -> None:
    wt = repo.add("feat")
    repo.commit(wt)
    repo.git("branch", "other")
    repo.git("merge", "-q", "--ff-only", "feat")
    repo.git("push", "-q")
    assert repo.entry("feat").safe and repo.entry("other").safe
    change(repo)
    for name in ("feat", "other"):
        entry = repo.entry(name)
        assert_kept(entry, "unconfirmed-remote")
        assert "could not confirm with the remote" in entry.reason


def test_a_folder_named_origin_is_not_taken_for_the_remote(repo: Repo) -> None:
    repo.add("feat")
    _unconfigured(repo)
    repo.git("clone", "-q", "--bare", str(repo.origin), "origin")
    assert_kept(repo.entry("feat"), "unconfirmed-remote")


def test_detached_commits_on_a_branch_the_remote_deleted_are_kept(repo: Repo) -> None:
    wt = repo.add("feat")
    repo.commit(wt, text="draft\n")
    repo.commit(wt, text="final\n")
    repo.git("push", "-q", "origin", "feat")
    repo.git("switch", "-q", "--detach", cwd=wt)
    repo.git("branch", "-q", "-D", "feat")
    repo.commit(repo.path, text="final\n")
    repo.git("push", "-q")
    assert repo.entry("feat").safe
    repo.git("update-ref", "-d", "refs/heads/feat", cwd=repo.origin)
    assert codes(repo.entry("feat")) == {"unsaved-commit", "lost-commits"}


# --- rule 3e: unconfirmed merges ----------------------------------------------


def test_unmerged_branch_is_kept(repo: Repo) -> None:
    repo.commit(repo.add("open"))
    assert codes(repo.entry("open")) == {"not-merged"}


def test_partly_landed_branch_is_kept(repo: Repo) -> None:
    wt = repo.add("partial")
    repo.commit(wt, "a.txt")
    repo.git("cherry-pick", "partial")
    repo.git("push", "-q")
    repo.commit(wt, "b.txt")
    assert codes(repo.entry("partial")) == {"not-merged"}


def test_change_that_differs_only_in_whitespace_is_kept(repo: Repo) -> None:
    wt = repo.add("indent")
    repo.commit(wt, "code.py", "if a:\n    b()\n    c()\n")
    repo.commit(repo.path, "code.py", "if a:\n    b()\nc()\n")
    repo.git("push", "-q")
    assert codes(repo.entry("indent")) == {"not-merged"}


def test_branch_deleted_on_the_remote_but_not_merged_is_kept(repo: Repo) -> None:
    wt = repo.add("gone")
    repo.commit(wt)
    repo.git("push", "-q", "-u", "origin", "gone", cwd=wt)
    repo.git("push", "-q", "origin", "--delete", "gone")
    entry = repo.entry("gone")
    assert codes(entry) == {"not-merged"}
    assert "does not prove" in entry.reason


def test_squash_merged_branch_without_a_worktree_is_kept(repo: Repo) -> None:
    wt = repo.add("squashed")
    repo.commit(wt)
    repo.git("merge", "-q", "--squash", "squashed")
    repo.git("commit", "-q", "-m", "squash")
    repo.git("push", "-q")
    repo.git("worktree", "remove", str(wt))
    assert codes(repo.entry("squashed")) == {"needs-force"}


def test_nothing_is_safe_without_an_origin_default_branch(repo: Repo) -> None:
    repo.add("local")
    repo.git("remote", "remove", "origin")
    assert codes(repo.entry("local")) == {"unconfirmed-remote", "not-merged"}


def test_branch_or_tag_named_like_the_remote_branch_is_not_trusted(repo: Repo) -> None:
    wt = repo.add("open")
    sha = repo.commit(wt)
    repo.git("branch", "origin/main", sha)
    repo.git("tag", "origin/main", sha)
    assert codes(repo.entry("open")) == {"not-merged"}


def test_replaced_commit_is_not_trusted(repo: Repo) -> None:
    wt = repo.add("open")
    sha = repo.commit(wt)
    repo.git("replace", "--graft", "main", sha)
    assert codes(repo.entry("open")) == {"not-merged"}


@pytest.mark.parametrize("check", [c.__name__ for c in (hygiene.check_location, *hygiene.WORKTREE_CHECKS)])
def test_a_check_that_fails_reads_as_not_safe(repo: Repo, monkeypatch, check: str) -> None:
    repo.add("plain")
    assert repo.entry("plain").safe

    def broken(ctx, entry):
        raise GitError("git timed out")

    broken.__name__ = check
    monkeypatch.setattr(hygiene, check, broken)
    monkeypatch.setattr(
        hygiene, "WORKTREE_CHECKS", tuple(broken if c.__name__ == check else c for c in hygiene.WORKTREE_CHECKS)
    )
    report = repo.report()
    assert_kept(report.entries[0], "unknown")
    assert report.errors


def test_reftable_repository_is_kept(repo: Repo) -> None:
    repo.add("plain")
    if "reftable" not in repo.git("init", "-h", check=False) and not _supports_reftable(repo):
        pytest.skip("this Git has no reftable support")
    repo.git("refs", "migrate", "--ref-format=reftable", check=False)
    if repo.git("rev-parse", "--show-ref-format") != "reftable":
        table = Path(repo.root / "table")
        repo.git("clone", "-q", "--ref-format=reftable", str(repo.origin), str(table), cwd=repo.root)
        repo.git("worktree", "add", "-q", "-b", "plain", str(repo.root / "table-wt"), cwd=table)
        entry = hygiene.inspect_repo(table).entries[0]
    else:
        entry = repo.entry("plain")
    assert_kept(entry, "unknown")


def _supports_reftable(repo: Repo) -> bool:
    proc = subprocess.run(
        ["git", "init", "-q", "--ref-format=reftable", str(repo.root / "probe")], capture_output=True, check=False
    )
    return proc.returncode == 0


# --- rule 3f: moved and unreadable folders ------------------------------------


def test_missing_folder_is_kept(repo: Repo) -> None:
    shutil.rmtree(repo.add("deleted"))
    assert_kept(repo.entry("deleted"), "moved-or-missing")


def test_folder_moved_by_hand_is_kept(repo: Repo) -> None:
    wt = repo.add("before")
    wt.rename(repo.root / "after")
    assert_kept(repo.entry("before"), "moved-or-missing")


def test_folders_swapped_by_hand_are_kept(repo: Repo) -> None:
    a, b = repo.add("a"), repo.add("b")
    a.rename(repo.root / "tmp")
    b.rename(a)
    (repo.root / "tmp").rename(b)
    assert_kept(repo.entry("a"), "moved-or-missing")
    assert_kept(repo.entry("b"), "moved-or-missing")


@pytest.mark.parametrize("replacement", ["empty", "repository", "file"])
def test_folder_replaced_by_another_is_kept(repo: Repo, replacement: str) -> None:
    wt = repo.add("replaced")
    shutil.rmtree(wt)
    if replacement == "file":
        wt.write_text("not a folder", encoding="utf-8")
    else:
        wt.mkdir()
    if replacement == "repository":
        repo.git("init", "-q", cwd=wt)
    assert_kept(repo.entry("replaced"), "moved-or-missing")


def test_unreadable_folder_is_kept(repo: Repo, monkeypatch) -> None:
    wt = repo.add("private")
    real = os.scandir

    def deny(path="."):
        if Path(path) == wt:
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", deny)
    assert_kept(repo.entry("private"), "moved-or-missing")


def test_unreadable_folder_inside_is_kept(repo: Repo, monkeypatch) -> None:
    wt = repo.add("partly")
    (wt / "sub").mkdir()
    real = os.scandir

    def deny(path="."):
        if Path(path) == wt / "sub":
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", deny)
    assert_kept(repo.entry("partly"), "unknown")


def test_damaged_git_entry_is_kept(repo: Repo) -> None:
    wt = repo.add("damaged")
    (Path(repo.git("rev-parse", "--absolute-git-dir", cwd=wt)) / "gitdir").unlink()
    entries = [e for e in repo.report().entries if e.kind == "worktree"]
    assert entries
    for entry in entries:
        assert_kept(entry, "moved-or-missing")


# --- other reasons -------------------------------------------------------------


def test_locked_worktree_is_kept(repo: Repo) -> None:
    repo.git("worktree", "lock", "--reason", "agent", str(repo.add("held")))
    assert codes(repo.entry("held")) == {"locked"}


def test_default_branch_is_kept(repo: Repo) -> None:
    repo.git("checkout", "-q", "-b", "elsewhere")
    repo.git("worktree", "add", "-q", str(repo.root / "main-wt"), "main")
    assert codes(repo.entry("main-wt")) == {"default-branch"}


def test_worktree_you_are_in_is_kept(repo: Repo, monkeypatch) -> None:
    monkeypatch.chdir(repo.add("here"))
    assert codes(repo.entry("here")) == {"in-use"}


def test_worktree_open_in_orca_is_kept(repo: Repo) -> None:
    wt = repo.add("open-in-orca")
    active = {hygiene.norm_path(wt): "orca:active"}
    assert codes(repo.entry("open-in-orca", active_paths=active)) == {"in-use"}


def test_nothing_is_safe_if_orca_cannot_be_asked(repo: Repo) -> None:
    repo.add("maybe-open")
    assert codes(repo.entry("maybe-open", active_error="not on PATH")) == {"in-use"}


@pytest.mark.skipif(os.name != "nt", reason="junctions are Windows only")
@pytest.mark.parametrize("has_file", [True, False])
def test_junction_is_kept(repo: Repo, has_file: bool) -> None:
    wt = repo.add("linked")
    shared = repo.root / "shared"
    shared.mkdir()
    if has_file:
        (shared / "x").write_text("x", encoding="utf-8")
    (wt / "node_modules" / "deep").mkdir(parents=True)
    link = wt / "node_modules" / "deep" / "link"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(shared)], check=True, capture_output=True)
    try:
        assert_kept(repo.entry("linked"), "linked-folder")
    finally:
        os.rmdir(link)


# --- names that could paste wrongly ----------------------------------------------

UNSAFE = [
    "it's$x", "a\u2018b", "a\u2019b", "a\u201cb", "a`b", "$(x)", "a;b", "a&b", "x!y", "%PATH%", "#1", "{a}", "@x",
    "caf\u00e9", "a\u2028b",
]  # fmt: skip
UNSAFE_FOLDERS = UNSAFE + ["-lead"] + ([] if os.name == "nt" else ['a"b', "a\nb", "a*b"])


def assert_no_command(entry) -> None:
    assert entry.commands == []
    assert "no command printed" in entry.command_note and "by hand" in entry.command_note


@pytest.mark.parametrize("name", UNSAFE_FOLDERS, ids=ascii)
def test_no_command_is_printed_for_an_unsafe_folder_name(repo: Repo, name: str) -> None:
    wt = repo.root / name
    repo.git("worktree", "add", "-q", "-b", "odd", str(wt), "main")
    entry = repo.entry("odd")
    assert entry.safe
    assert_no_command(entry)
    (wt / "notes.txt").write_text("x\n", encoding="utf-8")
    entry = repo.entry("odd")
    assert codes(entry) == {"changes"}
    assert_no_command(entry)


@pytest.mark.parametrize("name", [*UNSAFE, "-x", "-D", "--force", "team/-x"], ids=ascii)
def test_no_command_is_printed_for_an_unsafe_branch_name(repo: Repo, name: str) -> None:
    repo.git("update-ref", f"refs/heads/{name}", "main")
    repo.git("branch", "plain")
    assert_no_command(repo.entry(name))
    assert repo.entry("plain").commands  # other entries are not affected


def test_no_command_is_printed_in_a_repository_with_an_unsafe_name(tmp_path: Path) -> None:
    repo = Repo(tmp_path, "it's$x")
    repo.add("plain")
    repo.git("branch", "alone")
    for entry in repo.report().entries:
        assert_no_command(entry)


@pytest.mark.parametrize("name", ['a"b', "a\nb", "a\tb", "a*b", "a|b", "a<b", "a~b", "a^b", "", "-x", "a/-x", "a\\-x"])
def test_unsafe_names_are_recognized(name: str) -> None:
    assert not is_safe_name(name)
