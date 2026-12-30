"""Tests for synthetic baseline-vs-tuned and existing-repo benchmarks."""

from __future__ import annotations

from pathlib import Path

from git_worktree_accel.bench import run_repo_benchmark, run_synthetic_benchmark

from .conftest import init_synthetic_repo


def test_synthetic_benchmark_runs_and_cleans_up(tmp_path: Path) -> None:
    bench_tmp = tmp_path / "bench-tmp"
    bench_tmp.mkdir()
    report = run_synthetic_benchmark(
        file_count=30,
        commit_count=3,
        status_runs=2,
        worktree_runs=1,
        include_fsmonitor=False,
        temp_dir=bench_tmp,
    )
    assert report.schema == "git-worktree-accel.bench.v1"
    assert report.file_count == 30
    assert report.commit_count == 3
    assert len(report.baseline.status.samples_ms) == 2
    assert len(report.tuned.status.samples_ms) == 2
    assert report.baseline.worktree_add.median_ms >= 0
    assert report.tuned.worktree_add.median_ms >= 0
    assert report.status_speedup > 0
    assert report.cleanup_verified is True
    assert list(bench_tmp.iterdir()) == []


def test_repo_benchmark_non_destructive_and_errors(tmp_path: Path, git_env_fixture: dict[str, str]) -> None:
    repo = tmp_path / "existing-repo"
    init_synthetic_repo(repo, git_env_fixture, with_commit=True, repack=True)
    wt_tmp = tmp_path / "wt-tmp"
    wt_tmp.mkdir()

    rep = run_repo_benchmark(repo, status_runs=2, worktree_runs=1, temp_dir=wt_tmp, env=git_env_fixture)
    assert rep.status == "ok"
    assert len(rep.status_runs_ms) == 2
    assert len(rep.worktree_add_runs_ms) == 1
    assert len(rep.worktree_remove_runs_ms) == 1
    assert rep.cleanup_verified is True
    assert list(wt_tmp.iterdir()) == []

    missing = run_repo_benchmark(tmp_path / "absent", env=git_env_fixture)
    assert missing.status == "error"
    assert missing.error == "benchmark_repo_absent"
