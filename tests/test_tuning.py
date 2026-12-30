"""Tests for audit, apply, NTFS tuning profile, and Defender command previews."""

from __future__ import annotations

from pathlib import Path

from git_worktree_accel.tuning import (
    TUNING_PROFILE,
    apply_repo,
    audit_repo,
    build_defender_commands,
)

from .conftest import git_run, init_synthetic_repo


def test_audit_and_apply_cycle_on_synthetic_repo(tmp_path: Path, git_env_fixture: dict[str, str]) -> None:
    repo = tmp_path / "repo"
    init_synthetic_repo(repo, git_env_fixture, with_commit=True, repack=True)

    before = audit_repo(repo, include_fsmonitor=False, env=git_env_fixture)
    assert before.status == "needs_tuning"
    assert before.matched_count < before.total_settings
    assert before.pack_count >= 1
    assert before.multi_pack_index_exists is False

    dry = apply_repo(repo, dry_run=True, include_fsmonitor=False, env=git_env_fixture)
    assert dry.status == "dry_run"
    assert dry.dry_run is True
    assert "core.fscache" in dry.changes
    assert dry.commit_graph_action == "would_write"
    assert dry.multi_pack_index_action == "would_write"
    # Dry-run must not mutate git config or indexes.
    still_untuned = audit_repo(repo, include_fsmonitor=False, env=git_env_fixture)
    assert still_untuned.matched_count == before.matched_count
    assert still_untuned.commit_graph_exists is False

    applied = apply_repo(repo, dry_run=False, include_fsmonitor=False, env=git_env_fixture)
    assert applied.status == "ok"
    assert applied.commit_graph_action == "written"
    assert applied.commit_graph_exists is True
    assert applied.multi_pack_index_action == "written"
    assert applied.multi_pack_index_exists is True
    assert applied.config["core.fscache"] == "true"
    assert applied.config["core.untrackedCache"] == "true"
    assert applied.config["feature.manyFiles"] == "true"
    assert applied.config["index.threads"] == "true"
    assert applied.config["gc.auto"] == "0"

    after = audit_repo(repo, include_fsmonitor=False, env=git_env_fixture)
    assert after.status == "tuned"
    assert after.matched_count == after.total_settings
    assert after.commit_graph_exists is True
    assert after.multi_pack_index_exists is True

    # Idempotent second apply makes zero config changes.
    second = apply_repo(repo, dry_run=False, include_fsmonitor=False, env=git_env_fixture)
    assert second.status == "ok"
    assert second.changes == {}


def test_apply_preserves_dirty_worktree_byte_for_byte(tmp_path: Path, git_env_fixture: dict[str, str]) -> None:
    repo = tmp_path / "dirty-repo"
    init_synthetic_repo(repo, git_env_fixture, with_commit=True, repack=True)

    tracked = repo / "README.txt"
    untracked = repo / "scratch-notes.txt"
    modified_bytes = b"dirty edit\r\nexact bytes 0123456789\n"
    untracked_bytes = b"untracked draft\r\nkeep intact\r\n"
    tracked.write_bytes(modified_bytes)
    untracked.write_bytes(untracked_bytes)

    before_status = git_run(repo, "status", "--porcelain", env=git_env_fixture).stdout
    res = apply_repo(repo, dry_run=False, include_fsmonitor=False, env=git_env_fixture)
    assert res.status == "ok"

    after_status = git_run(repo, "status", "--porcelain", env=git_env_fixture).stdout
    assert after_status == before_status
    assert tracked.read_bytes() == modified_bytes
    assert untracked.read_bytes() == untracked_bytes


def test_empty_repo_and_absent_and_non_git_handling(tmp_path: Path, git_env_fixture: dict[str, str]) -> None:
    empty_repo = tmp_path / "empty"
    init_synthetic_repo(empty_repo, git_env_fixture, with_commit=False)
    empty_res = apply_repo(empty_repo, include_fsmonitor=False, env=git_env_fixture)
    assert empty_res.status == "ok"
    assert empty_res.commit_graph_action == "skipped_no_commits"
    assert empty_res.multi_pack_index_action == "skipped_no_packs"

    absent_res = audit_repo(tmp_path / "missing", env=git_env_fixture)
    assert absent_res.status == "skipped_absent"

    plain_dir = tmp_path / "not-a-repo"
    plain_dir.mkdir()
    plain_res = audit_repo(plain_dir, env=git_env_fixture)
    assert plain_res.status == "error"
    assert plain_res.error == "not_a_git_repository"


def test_fsmonitor_setting_included_by_default_in_profile(tmp_path: Path, git_env_fixture: dict[str, str]) -> None:
    keys = {s.key for s in TUNING_PROFILE}
    for required in (
        "core.fscache",
        "core.untrackedCache",
        "core.fsmonitor",
        "feature.manyFiles",
        "index.threads",
        "gc.auto",
    ):
        assert required in keys

    repo = tmp_path / "fsm-audit"
    init_synthetic_repo(repo, git_env_fixture, with_commit=True)
    report = audit_repo(repo, include_fsmonitor=True, env=git_env_fixture)
    audited_keys = {s.key for s in report.settings}
    assert "core.fsmonitor" in audited_keys


def test_defender_preview_is_print_only_and_escapes_quotes(tmp_path: Path) -> None:
    quoted_dir = tmp_path / "dev's-repo"
    quoted_dir.mkdir()
    preview = build_defender_commands([quoted_dir, quoted_dir], include_git_processes=True)
    assert preview.print_only is True
    assert preview.elevated_required is True
    assert len(preview.paths) == 1
    assert any("dev''s-repo" in cmd for cmd in preview.commands)
    assert any("Add-MpPreference -ExclusionProcess 'git.exe'" == cmd for cmd in preview.commands)

    no_proc = build_defender_commands([quoted_dir], include_git_processes=False)
    assert no_proc.processes == []
    assert all("-ExclusionProcess" not in cmd for cmd in no_proc.commands)
