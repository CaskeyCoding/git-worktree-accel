# git-worktree-accel

> **Archived and unmaintained (January 2027). Do not use this tool to remove worktrees or branches.**
>
> Review of version 0.1.0 found that its cleanup commands can delete work that is not safe to delete, including a nested repository inside a worktree, commits that exist nowhere else, and edits set aside during a paused rebase. Two attempts to fix this, and two attempts at a report-only version, did not pass independent review. If you have 0.1.0 installed, do not run any command or flag that removes, prunes or cleans up worktrees or branches. Use `git worktree list`, `git status` and `git worktree remove` (without `--force`) yourself instead.
>
> The review also found that `audit --defender-commands` can print unsafe commands for unusual folder names; read any printed command before running it. The code stays here for reference.

[![CI](https://github.com/CaskeyCoding/git-worktree-accel/actions/workflows/ci.yml/badge.svg)](https://github.com/CaskeyCoding/git-worktree-accel/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Zero-dependency Windows NTFS Git worktree accelerator, parallel-agent worktree hygiene doctor, and reproducible benchmark harness.

Built for Windows developers running parallel coding agents (Claude Code, Codex CLI, Cursor, Orca, or raw `git worktree`) where default Git settings and NTFS metadata walks turn `git status` and `git worktree add` into a bottleneck.

## Quickstart

Run directly with [`uvx`](https://docs.astral.sh/uv/) (zero runtime dependencies, Python 3.11+):

```powershell
uvx git-worktree-accel audit . --defender-commands
```

Or install locally with `pip`:

```powershell
pip install git-worktree-accel
```

### Common Commands

```powershell
# 1. Inspect repo-local NTFS Git settings (read-only) + preview Defender exclusions
git-worktree-accel audit . --defender-commands

# 2. Apply safe repo-local tuning, commit-graph (changed-paths), and multi-pack-index
git-worktree-accel apply .

# 3. Scan linked worktrees across parallel coding agents (read-only)
git-worktree-accel doctor . --verbose

# 4. Preview orphaned .git/worktrees metadata cleanup (dry-run by default)
git-worktree-accel prune-orphans . --dry-run

# 5. Execute safe orphan metadata pruning (never touches locked, dirty, or unmerged trees)
git-worktree-accel prune-orphans . --apply

# 6. Run a reproducible baseline-vs-tuned synthetic NTFS benchmark
git-worktree-accel bench --files 500 --commits 15
```

## Benchmark (Windows NTFS)

Measured on Windows NTFS (`git version 2.55.0.windows.2`) with a fresh 400-file, 15-commit synthetic repository (`git-worktree-accel bench --files 400 --commits 15 --runs 5 --worktree-runs 3`, isolated from host `~/.gitconfig`):

| Metric | Baseline (median) | Tuned (median) | Speedup |
|---|---:|---:|---:|
| `git status --porcelain` | 110.18 ms | 95.47 ms | **1.15x** |
| `git worktree add --detach` | 573.28 ms | 736.77 ms | 0.78x* |
| Full worktree add + remove cycle | 2,846.32 ms | 2,706.66 ms | **1.05x** |

*\*Why `worktree add` varies on small `%TEMP%` repos:* on a 400-file synthetic tree inside an unexcluded `%TEMP%` folder, real-time Windows Defender file-create scanning and NTFS process startup dominate worktree checkout (~570-740 ms) and removal (~2 s). Git's `core.fscache`, `core.untrackedCache`, `core.preloadIndex`, commit-graph, and multi-pack-index gains scale up sharply on multi-thousand-file repositories, while pairing them with Windows Defender path/process exclusions (`--defender-commands`) removes the AV bottleneck on `git worktree add`.

Run `git-worktree-accel bench` on your own machine to reproduce these numbers on your disk and Git version (try `--files 2000` or `--with-fsmonitor` to compare on larger trees), or benchmark an existing repo non-destructively with `git-worktree-accel bench --repo <path>`.

## What `audit` & `apply` Tune

All changes are strictly **repo-local** (`git config --local`) and non-destructive:

| Setting | Target | Why it matters on Windows NTFS |
|---|---|---|
| `core.fscache` | `true` | Caches Windows NTFS `stat()` calls across directory walks |
| `core.preloadIndex` | `true` | Parallelizes index stat refresh across worker threads |
| `core.untrackedCache` | `true` | Caches directory mtimes to avoid full untracked scans |
| `core.fsmonitor` | `true` | Uses Git's built-in file system monitor daemon (`--no-fsmonitor` to opt out) |
| `feature.manyFiles` | `true` | Enables index v4 and large-working-tree optimizations |
| `index.threads` | `true` | Auto-scales multi-threaded index loading and verification |
| `gc.auto` | `0` | Prevents surprise blocking auto-gc during parallel agent bursts |
| `gc.writeCommitGraph` | `true` | Keeps commit-graph fresh for fast `merge-base` and log queries |
| `fetch.writeCommitGraph` | `true` | Refreshes commit-graph automatically on fetch |
| `maintenance.auto` | `true` | Enables lightweight background maintenance |
| `maintenance.gc.enabled` | `false` | Disables pruning auto-gc while parallel worktrees share `.git/objects` |
| `maintenance.loose-objects.enabled` | `false` | Avoids pruning loose objects referenced by active worktrees |
| `maintenance.commit-graph.enabled` | `true` | Keeps commit-graph incrementally updated |
| `maintenance.incremental-repack.enabled` | `true` | Repacks incrementally without pruning live objects |

`apply` also builds the changed-path commit-graph (`git commit-graph write --reachable --changed-paths`) when commits exist and writes the multi-pack-index (`git multi-pack-index write`) when `.pack` files exist.

## Windows Defender Exclusion Preview (Print-Only)

Real-time antivirus scanning is often the single biggest contributor to Windows `git worktree add` latency. Passing `--defender-commands` to `audit` or `apply` prints copy-pasteable PowerShell commands for you to review and run manually in an elevated prompt:

```powershell
git-worktree-accel audit C:\code\my-repo --defender-commands
```

```powershell
Add-MpPreference -ExclusionPath 'C:\code\my-repo'
Add-MpPreference -ExclusionProcess 'git.exe'
Add-MpPreference -ExclusionProcess 'git-remote-https.exe'
Add-MpPreference -ExclusionProcess 'ssh.exe'
```

`git-worktree-accel` **never** elevates privileges, **never** calls `Add-MpPreference`, and **never** modifies Windows Defender automatically.

## Parallel-Agent Worktree Hygiene (`doctor` & `prune-orphans`)

Parallel coding agents leave behind stale worktrees, detached heads, and orphaned `.git/worktrees/*` admin entries after crashes or interrupted runs.

- `doctor` is **strictly read-only** and classifies every linked worktree (`protected`, `dirty`, `unmerged`, `detached`, `prunable`, `removable`), annotates likely agent sources (`claude-code`, `codex`, `cursor`, `orca`, `git-worktree`), and inspects `.git/worktrees/` directly for locked and orphaned entries.
- `prune-orphans` is **dry-run by default**. Pass `--apply` to run `git worktree prune` for missing/orphaned metadata. Clean, verified-merged worktrees are only removed if you explicitly pass **both** `--apply --remove-merged`.

## Safety Guarantees

- **Zero destructive Git commands** in tuning or diagnostics: never calls `git reset`, `git clean`, `git checkout`, `git branch -D`, or `git worktree remove --force`.
- **Byte-for-byte preservation** of dirty working trees, staged changes, untracked files, and stashes during `audit` and `apply`.
- **Fail-closed hygiene protection**:
  - Primary checkouts, `main`/`master`/default branches, bare worktrees, and locked worktrees are always protected.
  - Dirty worktrees, unmerged branches, and unmerged detached HEADs are never removed.
  - Repos without an `origin/<default>` ref fail closed unless `--allow-local-base` is explicitly passed.
  - Worktrees containing gitignored junctions/symlinks (e.g., shared `node_modules` junctions) or nested `.git` checkouts are automatically protected.
  - Optional live Orca session checks (`--check-orca`) fail closed if the query cannot complete.
- **No silent privilege escalation**: Defender commands are strictly print-only.

## Optional PowerShell Wrapper

If you prefer a standalone PowerShell script on Windows without installing Python:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts\Invoke-GitWorktreeAccel.ps1 -Repos C:\code\my-repo -AuditOnly -DefenderCommands
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts\Invoke-GitWorktreeAccel.ps1 -Repos C:\code\my-repo -Benchmark -ReceiptPath receipt.json
```

## License

MIT License — Copyright (c) 2026 Eric Caskey. See [LICENSE](LICENSE).
