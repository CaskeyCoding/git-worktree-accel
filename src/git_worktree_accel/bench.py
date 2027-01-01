"""Reproducible synthetic and existing-repo Git worktree NTFS benchmark harness."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import platform
import shutil
import stat
import statistics
import subprocess
import tempfile
import time
import uuid

from .git_ops import git_env, norm_path, resolve_git_common_dir, run_git
from .tuning import apply_repo


@dataclass
class TimingStats:
    samples_ms: list[float]
    min_ms: float
    median_ms: float
    mean_ms: float
    max_ms: float


@dataclass
class PhaseBenchmark:
    label: str
    status: TimingStats
    worktree_add: TimingStats
    worktree_remove: TimingStats
    worktree_cycle: TimingStats


@dataclass
class SyntheticBenchReport:
    schema: str
    platform: str
    git_version: str
    file_count: int
    commit_count: int
    status_runs: int
    worktree_runs: int
    include_fsmonitor: bool
    baseline: PhaseBenchmark
    tuned: PhaseBenchmark
    status_speedup: float
    worktree_add_speedup: float
    worktree_cycle_speedup: float
    cleanup_verified: bool
    temp_root: str


@dataclass
class RepoBenchReport:
    schema: str
    repo: str
    status: str
    status_runs_ms: list[float] = field(default_factory=list)
    status_median_ms: float = 0.0
    worktree_add_runs_ms: list[float] = field(default_factory=list)
    worktree_add_median_ms: float = 0.0
    worktree_remove_runs_ms: list[float] = field(default_factory=list)
    worktree_remove_median_ms: float = 0.0
    cleanup_verified: bool = True
    error: str | None = None


def _summarize(samples: list[float]) -> TimingStats:
    ordered = sorted(samples)
    return TimingStats(
        samples_ms=[round(x, 2) for x in samples],
        min_ms=round(ordered[0], 2),
        median_ms=round(statistics.median(ordered), 2),
        mean_ms=round(statistics.fmean(ordered), 2),
        max_ms=round(ordered[-1], 2),
    )


def _safe_speedup(baseline_ms: float, tuned_ms: float) -> float:
    if tuned_ms <= 0:
        return 1.0
    return round(baseline_ms / tuned_ms, 2)


def _isolated_bench_env(root: Path) -> dict[str, str]:
    empty_cfg = root / "empty.gitconfig"
    if not empty_cfg.exists():
        empty_cfg.write_text("", encoding="utf-8")
    return git_env({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": str(empty_cfg),
    })


def _get_git_version(git_exe: str | None = None, env: dict[str, str] | None = None) -> str:
    res = run_git(None, ["--version"], git_exe=git_exe, read_only=False, env=env)
    return res.stdout.strip() if res.returncode == 0 else "unknown"


def _populate_synthetic_repo(
    repo: Path,
    *,
    file_count: int,
    commit_count: int,
    git_exe: str | None,
    env: dict[str, str],
) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    init = run_git(None, ["init", "-q", "-b", "main", str(repo)], git_exe=git_exe, env=env)
    if init.returncode != 0:
        raise RuntimeError(f"git init failed: {init.stderr.strip()}")

    areas = ("src/core", "src/cli", "src/utils", "packages/ui", "packages/api", "tests", "docs")
    for area in areas:
        (repo / area).mkdir(parents=True, exist_ok=True)

    payload_body = ("// synthetic benchmark fixture line 0123456789abcdef\n" * 16)
    for idx in range(file_count):
        area = areas[idx % len(areas)]
        subdir = repo / area / f"mod_{idx // 25:02d}"
        subdir.mkdir(parents=True, exist_ok=True)
        (subdir / f"file_{idx:04d}.txt").write_text(
            f"module={idx}\n{payload_body}",
            encoding="utf-8",
        )

    add_res = run_git(repo, ["add", "-A"], git_exe=git_exe, env=env)
    if add_res.returncode != 0:
        raise RuntimeError(f"git add failed: {add_res.stderr.strip()}")

    def _commit(msg: str) -> None:
        c = run_git(
            repo,
            [
                "-c", "user.name=Benchmark Bot",
                "-c", "user.email=bench@example.invalid",
                "commit", "-q", "-m", msg,
            ],
            git_exe=git_exe,
            env=env,
        )
        if c.returncode != 0:
            raise RuntimeError(f"git commit failed: {c.stderr.strip()}")

    _commit("initial synthetic tree")

    extra_commits = max(0, commit_count - 1)
    for c_idx in range(extra_commits):
        target_idx = c_idx % max(1, file_count)
        area = areas[target_idx % len(areas)]
        target = repo / area / f"mod_{target_idx // 25:02d}" / f"file_{target_idx:04d}.txt"
        with target.open("a", encoding="utf-8") as fh:
            fh.write(f"commit_revision={c_idx + 1}\n")
        run_git(repo, ["add", str(target.relative_to(repo))], git_exe=git_exe, env=env)
        _commit(f"synthetic commit {c_idx + 1}")

    # Repack into packfiles so MIDX and pack lookup behavior are realistic.
    run_git(repo, ["repack", "-ad", "-q"], git_exe=git_exe, env=env)


def _apply_baseline_config(
    repo: Path,
    *,
    git_exe: str | None,
    env: dict[str, str],
) -> None:
    baseline_settings = {
        "core.fscache": "false",
        "core.preloadIndex": "false",
        "core.untrackedCache": "false",
        "core.fsmonitor": "false",
        "feature.manyFiles": "false",
        "index.threads": "1",
    }
    for key, value in baseline_settings.items():
        run_git(repo, ["config", "--local", key, value], git_exe=git_exe, env=env)

    common = resolve_git_common_dir(repo, git_exe=git_exe, env=env)
    if common is not None:
        for artifact in (
            common / "objects" / "info" / "commit-graph",
            common / "objects" / "pack" / "multi-pack-index",
        ):
            if artifact.is_file():
                artifact.unlink()
        cg_dir = common / "objects" / "info" / "commit-graphs"
        if cg_dir.is_dir():
            shutil.rmtree(cg_dir, ignore_errors=True)


def _measure_phase(
    label: str,
    repo: Path,
    wt_root: Path,
    *,
    status_runs: int,
    worktree_runs: int,
    warmup_status: bool,
    git_exe: str | None,
    env: dict[str, str],
) -> PhaseBenchmark:
    if warmup_status:
        run_git(repo, ["status", "--porcelain"], git_exe=git_exe, env=env)

    status_samples: list[float] = []
    for _ in range(status_runs):
        t0 = time.perf_counter()
        st = run_git(repo, ["status", "--porcelain"], git_exe=git_exe, env=env)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if st.returncode != 0:
            raise RuntimeError(f"git status failed during {label}: {st.stderr.strip()}")
        status_samples.append(elapsed_ms)

    add_samples: list[float] = []
    remove_samples: list[float] = []
    cycle_samples: list[float] = []
    for idx in range(worktree_runs):
        wt_path = wt_root / f"wt-{label}-{idx}-{uuid.uuid4().hex[:8]}"
        try:
            t_add = time.perf_counter()
            add_res = run_git(
                repo,
                ["worktree", "add", "--detach", str(wt_path), "HEAD"],
                git_exe=git_exe,
                env=env,
            )
            add_ms = (time.perf_counter() - t_add) * 1000.0
            if add_res.returncode != 0:
                raise RuntimeError(f"git worktree add failed during {label}: {add_res.stderr.strip()}")

            t_rem = time.perf_counter()
            rem_res = run_git(
                repo,
                ["worktree", "remove", str(wt_path)],
                git_exe=git_exe,
                env=env,
            )
            rem_ms = (time.perf_counter() - t_rem) * 1000.0
            if rem_res.returncode != 0:
                raise RuntimeError(f"git worktree remove failed during {label}: {rem_res.stderr.strip()}")

            add_samples.append(add_ms)
            remove_samples.append(rem_ms)
            cycle_samples.append(add_ms + rem_ms)
        finally:
            if wt_path.exists():
                _discard_bench_worktree(str(repo), wt_path, git_exe=git_exe, env=env)

    return PhaseBenchmark(
        label=label,
        status=_summarize(status_samples),
        worktree_add=_summarize(add_samples),
        worktree_remove=_summarize(remove_samples),
        worktree_cycle=_summarize(cycle_samples),
    )


def _stop_fsmonitor_if_running(repo: Path, *, git_exe: str | None, env: dict[str, str]) -> None:
    try:
        run_git(repo, ["fsmonitor--daemon", "stop"], git_exe=git_exe, env=env, timeout=10.0)
    except Exception:
        pass


def _handle_remove_readonly(func, path: str, _exc_info) -> None:
    """Clear read-only bits (e.g., Git packfiles on Windows) and retry removal."""
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass


def _force_rmtree(path: Path, retries: int = 4) -> None:
    """Reliably remove a temporary directory tree on Windows NTFS."""
    for attempt in range(retries):
        if not path.exists():
            return
        shutil.rmtree(path, onerror=_handle_remove_readonly)
        if not path.exists():
            return
        time.sleep(0.15 * (attempt + 1))


def _is_registered(repo: str, wt_path: Path, *, git_exe: str | None, env: dict[str, str] | None) -> bool:
    """Return True if Git lists wt_path as a worktree, or cannot say."""
    try:
        res = run_git(repo, ["worktree", "list", "--porcelain"], git_exe=git_exe, read_only=True, env=env)
    except subprocess.TimeoutExpired:
        return True
    if res.returncode != 0:
        return True
    key = norm_path(wt_path)
    return any(
        norm_path(line[len("worktree "):]) == key
        for line in res.stdout.splitlines()
        if line.startswith("worktree ")
    )


def _discard_bench_worktree(
    repo: str, wt_path: Path, *, git_exe: str | None, env: dict[str, str] | None
) -> bool:
    """Delete a worktree this benchmark created, including its Git entry."""
    # Git refuses a half-deleted folder, but accepts the same entry once the
    # folder is gone, so try before and after deleting it.
    for _ in range(2):
        if not wt_path.exists() and not _is_registered(repo, wt_path, git_exe=git_exe, env=env):
            return True
        try:
            run_git(repo, ["worktree", "remove", "--force", str(wt_path)], git_exe=git_exe, env=env)
        except subprocess.TimeoutExpired:
            pass
        _force_rmtree(wt_path)
    return not wt_path.exists() and not _is_registered(repo, wt_path, git_exe=git_exe, env=env)


def run_synthetic_benchmark(
    *,
    file_count: int = 400,
    commit_count: int = 15,
    status_runs: int = 5,
    worktree_runs: int = 3,
    include_fsmonitor: bool = False,
    temp_dir: str | os.PathLike[str] | None = None,
    keep_temp: bool = False,
    git_exe: str | None = None,
) -> SyntheticBenchReport:
    """Create a synthetic temp Git repo and measure baseline vs tuned NTFS performance."""
    if file_count < 1:
        raise ValueError("file_count must be >= 1")
    if commit_count < 1:
        raise ValueError("commit_count must be >= 1")
    if status_runs < 1 or worktree_runs < 1:
        raise ValueError("status_runs and worktree_runs must be >= 1")

    base_tmp = os.fspath(temp_dir) if temp_dir is not None else None
    bench_root = Path(tempfile.mkdtemp(prefix="git-worktree-accel-bench-", dir=base_tmp))
    repo = bench_root / "synthetic-repo"
    wt_root = bench_root / "worktrees"
    wt_root.mkdir(parents=True, exist_ok=True)
    env = _isolated_bench_env(bench_root)
    git_ver = _get_git_version(git_exe=git_exe, env=env)

    try:
        _populate_synthetic_repo(
            repo,
            file_count=file_count,
            commit_count=commit_count,
            git_exe=git_exe,
            env=env,
        )

        _apply_baseline_config(repo, git_exe=git_exe, env=env)
        baseline = _measure_phase(
            "baseline",
            repo,
            wt_root,
            status_runs=status_runs,
            worktree_runs=worktree_runs,
            warmup_status=False,
            git_exe=git_exe,
            env=env,
        )

        apply_res = apply_repo(
            repo,
            dry_run=False,
            include_fsmonitor=include_fsmonitor,
            write_commit_graph=True,
            write_midx=True,
            git_exe=git_exe,
            env=env,
        )
        if apply_res.status != "ok":
            raise RuntimeError(f"apply_repo failed in benchmark: {apply_res.errors}")

        tuned = _measure_phase(
            "tuned",
            repo,
            wt_root,
            status_runs=status_runs,
            worktree_runs=worktree_runs,
            warmup_status=True,
            git_exe=git_exe,
            env=env,
        )
    finally:
        if include_fsmonitor and repo.exists():
            _stop_fsmonitor_if_running(repo, git_exe=git_exe, env=env)
        if not keep_temp and bench_root.exists():
            _force_rmtree(bench_root)

    cleanup_verified = True if keep_temp else (not bench_root.exists())
    return SyntheticBenchReport(
        schema="git-worktree-accel.bench.v1",
        platform=f"{platform.system()} {platform.release()}",
        git_version=git_ver,
        file_count=file_count,
        commit_count=commit_count,
        status_runs=status_runs,
        worktree_runs=worktree_runs,
        include_fsmonitor=include_fsmonitor,
        baseline=baseline,
        tuned=tuned,
        status_speedup=_safe_speedup(baseline.status.median_ms, tuned.status.median_ms),
        worktree_add_speedup=_safe_speedup(baseline.worktree_add.median_ms, tuned.worktree_add.median_ms),
        worktree_cycle_speedup=_safe_speedup(baseline.worktree_cycle.median_ms, tuned.worktree_cycle.median_ms),
        cleanup_verified=cleanup_verified,
        temp_root=str(bench_root),
    )


def _run_repo_benchmark(
    repo_path: str | os.PathLike[str],
    *,
    status_runs: int = 5,
    worktree_runs: int = 1,
    temp_dir: str | os.PathLike[str] | None = None,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> RepoBenchReport:
    repo_str = os.path.abspath(os.fspath(repo_path))
    if not os.path.isdir(repo_str):
        return RepoBenchReport(
            schema="git-worktree-accel.repo-bench.v1",
            repo=repo_str,
            status="error",
            cleanup_verified=True,
            error="benchmark_repo_absent",
        )

    head_check = run_git(
        repo_str,
        ["rev-parse", "--verify", "--quiet", "HEAD"],
        git_exe=git_exe,
        no_optional_locks=True,
        read_only=True,
        env=env,
    )
    if head_check.returncode != 0:
        return RepoBenchReport(
            schema="git-worktree-accel.repo-bench.v1",
            repo=repo_str,
            status="error",
            cleanup_verified=True,
            error="benchmark_repo_no_head",
        )

    status_samples: list[float] = []
    for _ in range(max(1, status_runs)):
        t0 = time.perf_counter()
        st = run_git(repo_str, ["status", "--porcelain"], git_exe=git_exe, env=env)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if st.returncode != 0:
            return RepoBenchReport(
                schema="git-worktree-accel.repo-bench.v1",
                repo=repo_str,
                status="error",
                cleanup_verified=True,
                error=f"status_failed:{st.stderr.strip()}",
            )
        status_samples.append(round(elapsed_ms, 2))

    add_samples: list[float] = []
    rem_samples: list[float] = []
    base_tmp = os.fspath(temp_dir) if temp_dir is not None else None
    wt_root = Path(tempfile.mkdtemp(prefix="git-worktree-accel-repobench-", dir=base_tmp))
    bench_error: str | None = None
    leftovers: list[str] = []

    try:
        for idx in range(max(1, worktree_runs)):
            wt_path = wt_root / f"wt-{idx}-{uuid.uuid4().hex[:8]}"
            try:
                t_add = time.perf_counter()
                add_res = run_git(
                    repo_str,
                    ["worktree", "add", "--detach", str(wt_path), "HEAD"],
                    git_exe=git_exe,
                    env=env,
                )
                add_ms = round((time.perf_counter() - t_add) * 1000.0, 2)
                if add_res.returncode != 0:
                    bench_error = f"worktree_add_failed:{add_res.stderr.strip()}"
                    break
                add_samples.append(add_ms)

                t_rem = time.perf_counter()
                rem_res = run_git(
                    repo_str,
                    ["worktree", "remove", str(wt_path)],
                    git_exe=git_exe,
                    env=env,
                )
                rem_ms = round((time.perf_counter() - t_rem) * 1000.0, 2)
                if rem_res.returncode != 0:
                    bench_error = f"worktree_remove_failed:{rem_res.stderr.strip()}"
                    break
                rem_samples.append(rem_ms)
            except subprocess.TimeoutExpired as exc:
                bench_error = str(exc)
                break
            finally:
                if not _discard_bench_worktree(repo_str, wt_path, git_exe=git_exe, env=env):
                    leftovers.append(str(wt_path))
    finally:
        if wt_root.exists():
            _force_rmtree(wt_root)

    cleanup_verified = not wt_root.exists() and not leftovers
    if leftovers:
        note = f"benchmark worktree remains or is still registered: {', '.join(leftovers)}"
        bench_error = f"{bench_error}; {note}" if bench_error else note
    if not cleanup_verified and bench_error is None:
        bench_error = "benchmark_temp_dir_remained"

    return RepoBenchReport(
        schema="git-worktree-accel.repo-bench.v1",
        repo=repo_str,
        status="ok" if bench_error is None else "error",
        status_runs_ms=status_samples,
        status_median_ms=round(statistics.median(status_samples), 2),
        worktree_add_runs_ms=add_samples,
        worktree_add_median_ms=round(statistics.median(add_samples), 2) if add_samples else 0.0,
        worktree_remove_runs_ms=rem_samples,
        worktree_remove_median_ms=round(statistics.median(rem_samples), 2) if rem_samples else 0.0,
        cleanup_verified=cleanup_verified,
        error=bench_error,
    )


def run_repo_benchmark(
    repo_path: str | os.PathLike[str],
    *,
    status_runs: int = 5,
    worktree_runs: int = 1,
    temp_dir: str | os.PathLike[str] | None = None,
    git_exe: str | None = None,
    env: dict[str, str] | None = None,
) -> RepoBenchReport:
    """Benchmark an existing repo with a temporary detached worktree, removed afterwards."""
    try:
        return _run_repo_benchmark(
            repo_path,
            status_runs=status_runs,
            worktree_runs=worktree_runs,
            temp_dir=temp_dir,
            git_exe=git_exe,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        return RepoBenchReport(
            schema="git-worktree-accel.repo-bench.v1",
            repo=os.path.abspath(os.fspath(repo_path)),
            status="error",
            cleanup_verified=True,
            error=str(exc),
        )


def format_synthetic_bench_text(report: SyntheticBenchReport) -> str:
    lines = [
        f"Synthetic NTFS Benchmark ({report.file_count} files, {report.commit_count} commits)",
        f"Platform: {report.platform} | {report.git_version} | fsmonitor={'on' if report.include_fsmonitor else 'off'}",
        "",
        f"{'Metric':<24} {'Baseline (ms)':>14} {'Tuned (ms)':>14} {'Speedup':>10}",
        "-" * 66,
        (
            f"{'git status (median)':<24} "
            f"{report.baseline.status.median_ms:>14.2f} "
            f"{report.tuned.status.median_ms:>14.2f} "
            f"{report.status_speedup:>9.2f}x"
        ),
        (
            f"{'worktree add (median)':<24} "
            f"{report.baseline.worktree_add.median_ms:>14.2f} "
            f"{report.tuned.worktree_add.median_ms:>14.2f} "
            f"{report.worktree_add_speedup:>9.2f}x"
        ),
        (
            f"{'worktree cycle (median)':<24} "
            f"{report.baseline.worktree_cycle.median_ms:>14.2f} "
            f"{report.tuned.worktree_cycle.median_ms:>14.2f} "
            f"{report.worktree_cycle_speedup:>9.2f}x"
        ),
        "",
        f"Temp cleanup verified: {report.cleanup_verified}",
    ]
    return "\n".join(lines)


def format_repo_bench_text(report: RepoBenchReport) -> str:
    lines = [
        f"Repository Benchmark: {report.repo}",
        f"  Status: {report.status}",
    ]
    if report.error:
        lines.append(f"  Error: {report.error}")
        return "\n".join(lines)
    lines.append(f"  git status median:      {report.status_median_ms:.2f} ms (runs: {report.status_runs_ms})")
    lines.append(f"  worktree add median:    {report.worktree_add_median_ms:.2f} ms (runs: {report.worktree_add_runs_ms})")
    lines.append(f"  worktree remove median: {report.worktree_remove_median_ms:.2f} ms (runs: {report.worktree_remove_runs_ms})")
    lines.append(f"  Temp cleanup verified:  {report.cleanup_verified}")
    return "\n".join(lines)
