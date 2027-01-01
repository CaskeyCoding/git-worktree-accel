# git-worktree-accel

[![CI](https://github.com/CaskeyCoding/git-worktree-accel/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/CaskeyCoding/git-worktree-accel/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

If you run several coding agents (Claude Code, Codex, Cursor, Orca) in parallel Git worktrees, they leave worktrees behind, and it is hard to tell which ones are safe to delete and which still hold unmerged work. `git-worktree-accel` sorts them for you and, when you ask, removes the ones that are clean and merged.

```console
$ git-worktree-accel doctor .
Git Worktree Doctor (read-only)

Repository: shop (C:\demo\shop)
  Primary: branch=main status=fresh dirty=0
  Worktrees: total=8 linked=7 prunable=1 locked=1 removable=2 dirty=1 unmerged=1 detached=0 protected=2
  Orphan .git/worktrees entries: 1
    [removable] (codex) C:/demo/codex/worktrees/add-search | branch=codex/add-search | squash-tree-noop(git-cherry),clean
    [prunable ] (codex) C:/demo/codex/worktrees/crashed | branch=codex/crashed | gitdir file points to non-existent location
    [protected] (git-worktree) C:/demo/linkdeps | branch=linkdeps | ignored-link:node_modules (ancestor-of-origin/main,clean)
    [protected] (git-worktree) C:/demo/release-check | branch=release-check | locked (keep for release)
    [removable] (claude-code) C:/demo/shop/.claude/worktrees/fix-login | branch=claude/fix-login | ancestor-of-origin/main,clean
    [unmerged ] (claude-code) C:/demo/shop/.claude/worktrees/new-api | branch=claude/new-api | not-merged-into-origin/main
    [dirty    ] (cursor) C:/demo/shop/.cursor/worktrees/cart | branch=cursor/cart | dirty (1)
```

That is captured output from a demo repository. `add-search` was squash-merged, and `doctor` still recognized it as merged. That works for single-commit branches; a squashed branch with several commits is reported as unmerged and kept.

## Quick start

You need Python 3.11+ and Git. Install from GitHub (the package is not on PyPI):

```sh
pip install git+https://github.com/CaskeyCoding/git-worktree-accel
```

Then, from the main checkout of any repository:

```sh
git-worktree-accel doctor .
```

With [uv](https://docs.astral.sh/uv/) you can skip the install:

```sh
uvx --from git+https://github.com/CaskeyCoding/git-worktree-accel git-worktree-accel doctor .
```

There are no runtime dependencies. CI runs the tests on Windows and Ubuntu with Python 3.11, 3.12 and 3.13. The tuning commands target Windows.

## Clean up worktrees

```sh
git-worktree-accel prune-orphans .                          # preview
git-worktree-accel prune-orphans . --apply                  # clear metadata for deleted worktree folders
git-worktree-accel prune-orphans . --remove-merged          # preview, including merged worktrees
git-worktree-accel prune-orphans . --apply --remove-merged  # also remove clean, merged worktrees
```

On the demo repository above, after the metadata was cleared, the last command printed:

```console
$ git-worktree-accel prune-orphans . --apply --remove-merged
Repository: C:\demo\shop [APPLIED]
  [done] remove_worktree: C:/demo/codex/worktrees/add-search -- squash-tree-noop(git-cherry),clean
  [done] remove_worktree: C:/demo/shop/.claude/worktrees/fix-login -- ancestor-of-origin/main,clean
  Locked (untouched): 1
  Active/dirty/unmerged (untouched): 3
```

### Ignored files such as `.env`

Removing a worktree deletes its whole folder. If a merged worktree holds gitignored files, `--remove-merged` refuses it, lists what would be lost (the count and the first 10 paths) and continues with the others:

```console
$ git-worktree-accel prune-orphans . --apply --remove-merged
Repository: C:\demo\shop [APPLIED]
  [done] remove_worktree: C:/demo/add-search -- ancestor-of-origin/main,clean
  [refused] remove_worktree: C:/demo/fix-login -- ancestor-of-origin/main,clean (pass --include-ignored to delete these files with the worktree)
    13 untracked or ignored file(s) would be lost:
      .env
      dist/chunk-1.js
      dist/chunk-10.js
      dist/chunk-11.js
      dist/chunk-12.js
      dist/chunk-2.js
      dist/chunk-3.js
      dist/chunk-4.js
      dist/chunk-5.js
      dist/chunk-6.js
      ... and 3 more
```

The exit status is 1 if any worktree was refused. Without `--apply`, you get the same list and exit status 0. To delete those worktrees and their ignored files, add `--include-ignored`. `doctor` still lists them as removable, because it reports merge status and does not list ignored files.

The branch is always kept.

### What is never removed

These stay in place even with `--apply` and every opt-in flag. Each has a test:

- locked worktrees;
- worktrees with modified, staged or untracked files;
- worktrees where a file on disk is marked skip-worktree or assume-unchanged, because Git hides edits to those files;
- branches and detached commits that are not merged into the default branch on `origin`;
- a worktree that has the default branch checked out, or that contains another worktree;
- worktrees that contain a Windows junction at any depth;
- worktrees with a gitignored symlink or nested Git repository in the top few folder levels;
- any worktree, if the repository has no default branch on `origin`. Pass `--allow-local-base` to compare with local `main` or `master` instead.

> **A worktree someone is using can look finished.** A new worktree with no commits yet counts as merged and clean. Only live Orca sessions can be detected, with `--check-orca`; if Orca cannot be reached, no worktree folder is removed. For any other tool, run `git worktree lock <path>` while it is in use.

### Everything that deletes or overwrites

| Command | What it deletes or overwrites | Guard |
|---|---|---|
| `prune-orphans --apply` | Git's entry for a worktree whose folder is already gone, including its staged changes and HEAD log | Refuses an entry whose commit is not on any branch or tag, and prints the commit id. `--prune-unreachable` overrides |
| `prune-orphans --apply --remove-merged` | The whole worktree folder | The list above, and refuses gitignored files. `--include-ignored` overrides only the ignored-files refusal |
| `bench` | Only the temporary folders and worktrees it created | Reports an error if any of them remain |
| `apply` | Values of the 14 Git settings in this repository | `--dry-run` shows them first, and the old values are printed |
| PowerShell script | The same Git settings, and the `-ReceiptPath` file | `-AuditOnly` leaves settings alone. Refuses an existing receipt unless you pass `-Force` |

A folder on a drive that is not connected looks deleted to Git. Lock those worktrees before you prune.

If a removal stops part way, the worktree is reported as `incomplete` with the number of files left, and the exit status is 1. Each Git command that reads has 30 seconds to finish and each one that writes has 10 minutes. Change that with `--git-timeout <seconds>`; `0` means no limit.

`doctor` does not change your files, index, refs or config. Its squash-merge check can add unreferenced objects to `.git/objects`. Run it from the main checkout: from a linked worktree, it labels that worktree as the primary one.

## Speed up `git status` on Windows

```sh
git-worktree-accel audit .            # show which settings differ, changes nothing
git-worktree-accel apply . --dry-run  # preview
git-worktree-accel apply .            # write the settings to this repository only
```

**Measured: median `git status` went from 50 ms to 38 ms (1.31x)** after `apply`, and the tuned copy was faster in 88 of 100 alternating pairs. Input: a synthetic 5,000-file repository. Machine: Intel Core Ultra 9 285H, Windows 11, Git 2.55.0.windows.2, Defender real-time protection on, other work running. The "before" copy used stock Git for Windows settings.

**`git worktree add` and `git worktree remove` did not get reliably faster.** In small samples on the same 5,000-file repository, `remove` was slower after `apply`. Measure your own repository before and after with `git-worktree-accel bench --repo .`, which adds and removes a temporary worktree.

`git-worktree-accel bench` builds a synthetic repository and compares the tuned settings with a baseline that has Git's caches and index threading turned off. Stock Git for Windows already enables some of those, so the results are not a before-and-after for a normal install.

<details>
<summary>The 14 settings <code>apply</code> writes</summary>

All are written with `git config --local`. To undo one, run `git config --local --unset <key>`; `apply` prints the previous values.

| Setting | Value | Effect |
|---|---|---|
| `core.fscache` | `true` | Reads and caches file metadata a directory at a time (Git for Windows) |
| `core.preloadIndex` | `true` | Compares the index with the filesystem in parallel |
| `core.untrackedCache` | `true` | Caches untracked-file scans, using directory mtimes |
| `core.fsmonitor` | `true` | Runs Git's file system monitor daemon (skip with `--no-fsmonitor`) |
| `feature.manyFiles` | `true` | Uses index version 4 and skips the index checksum |
| `index.threads` | `true` | Loads the index with a thread count based on the CPU |
| `gc.auto` | `0` | Turns off automatic garbage collection |
| `gc.writeCommitGraph` | `true` | Updates the commit-graph when `git gc` runs |
| `fetch.writeCommitGraph` | `true` | Updates the commit-graph after a fetch that downloads a pack |
| `maintenance.auto` | `true` | Lets Git run maintenance after some commands |
| `maintenance.gc.enabled` | `false` | Leaves full garbage collection out of maintenance |
| `maintenance.loose-objects.enabled` | `false` | Leaves loose-object cleanup out of maintenance |
| `maintenance.commit-graph.enabled` | `true` | Updates the commit-graph during maintenance |
| `maintenance.incremental-repack.enabled` | `true` | Repacks small packs during maintenance |

`apply` also writes a commit-graph with changed-path data, and a multi-pack-index when the repository has pack files. Modified, staged and untracked files and stashes stay as they were.

Because of `feature.manyFiles`, Git older than 2.13 cannot read the index, and `git fsck` before 2.40 reports it as corrupted.

</details>

### Windows Defender exclusions

`audit` and `apply` accept `--defender-commands`, which prints exclusion commands for you to review and run in an elevated PowerShell prompt. The tool never runs them. An exclusion means Defender stops scanning that path, so use it only for code you trust.

```console
$ git-worktree-accel audit C:\code\my-repo --defender-commands
  ...
  Add-MpPreference -ExclusionPath 'C:\code\my-repo'
  Add-MpPreference -ExclusionProcess 'git.exe'
  Add-MpPreference -ExclusionProcess 'git-remote-https.exe'
  Add-MpPreference -ExclusionProcess 'ssh.exe'
```

### Without Python

From a clone of this repository, the PowerShell script covers audit, apply and benchmark. It writes the settings unless you pass `-AuditOnly`.

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts\Invoke-GitWorktreeAccel.ps1 -Repos C:\code\my-repo -AuditOnly -DefenderCommands
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts\Invoke-GitWorktreeAccel.ps1 -Repos C:\code\my-repo -AuditOnly -Benchmark -ReceiptPath receipt.json
```

An existing receipt is not overwritten unless you add `-Force`.

## Options

Every command accepts `--json`. `audit`, `apply`, `doctor` and `prune-orphans` accept several paths, or `--root <dir>` to scan a folder of repositories. Run `git-worktree-accel <command> --help` for the rest.

## Development

```sh
pip install -e ".[dev]"
python -m pytest -q
```

Changes are listed in [CHANGELOG.md](CHANGELOG.md).

## License

MIT, copyright (c) 2026 Eric Caskey. See [LICENSE](LICENSE).
