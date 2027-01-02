# git-worktree-accel

[![CI](https://github.com/CaskeyCoding/git-worktree-accel/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/CaskeyCoding/git-worktree-accel/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

If you run several coding agents (Claude Code, Codex, Cursor, Orca) in parallel Git worktrees, they leave worktrees behind, and it is hard to tell which ones still hold work. `git-worktree-accel` tells you which are safe to remove, why, and the exact Git commands to run.

**It is report-only.** It never deletes, moves or changes anything in a repository, and it has no option that does. You run the commands yourself.

```console
$ git-worktree-accel doctor .
Git worktree report (nothing was changed; this tool never runs the commands it prints)

Repository: C:\demo\shop
  Main checkout: main, up to date, 0 changed file(s)
  Compared with: origin/main, as of the last fetch
  Safe to remove: 2 of 5

  SAFE worktree C:/demo/claude/fix-login (claude-code)
    branch: claude/fix-login
    why: merged into origin/main, and nothing in the folder is unsaved
    to remove it:
      git -C C:/demo/shop worktree remove C:/demo/claude/fix-login
      git -C C:/demo/shop branch -d claude/fix-login

  SAFE worktree C:/demo/codex/add-search (codex)
    branch: codex/add-search
    why: squash-merged: every changed file is on origin/main, and nothing in the folder is unsaved (the branch is kept, because git branch -d would refuse it)
    to remove it:
      git -C C:/demo/shop worktree remove C:/demo/codex/add-search

  KEEP worktree C:/demo/claude/new-api (claude-code)
    branch: claude/new-api
    why: not confirmed as merged into origin/main
    to look closer or save work:
      git -C C:/demo/claude/new-api status --ignored
      git -C C:/demo/shop log --oneline refs/remotes/origin/main..refs/heads/claude/new-api

  KEEP worktree C:/demo/codex/spike
    why: commit 197b97cf070f8d38186c6b70142137eaae1314a0 is not on any branch or remote branch
    why: not confirmed as merged into origin/main
    to look closer or save work:
      git -C C:/demo/shop branch rescue-197b97cf070f 197b97cf070f8d38186c6b70142137eaae1314a0
      git -C C:/demo/codex/spike status --ignored
      git -C C:/demo/shop log --oneline refs/remotes/origin/main..197b97cf070f8d38186c6b70142137eaae1314a0

  KEEP worktree C:/demo/cursor/cart (cursor)
    branch: cursor/cart
    why: 1 gitignored path(s) would be deleted too
      .env
    to look closer or save work:
      git -C C:/demo/cursor/cart status --ignored
```

That is captured output from a demo repository.

## Quick start

You need Python 3.11+ and Git. Install from GitHub (the package is not on PyPI):

```sh
pip install git+https://github.com/CaskeyCoding/git-worktree-accel
```

Then, in any repository:

```sh
git-worktree-accel doctor .
```

With [uv](https://docs.astral.sh/uv/) you can skip the install:

```sh
uvx --from git+https://github.com/CaskeyCoding/git-worktree-accel git-worktree-accel doctor .
```

There are no runtime dependencies. CI runs the tests on Windows and Ubuntu with Python 3.11, 3.12 and 3.13.

## Why it only reports

Version 0.1.0 could delete worktrees, and it could delete work that was not safe to delete: gitignored files such as `.env`, edits that Git hides, and commits that no branch pointed to. **If you have 0.1.0, do not run `prune-orphans --apply`.** Two attempts to fix it still missed cases, so version 0.2.0 removed deletion completely.

Now Git does the removing. `git worktree remove` without `--force` refuses a worktree where it sees changed or untracked files, and `git branch -d` refuses a branch it does not see as merged. The report never suggests `--force` or `-D`.

Options from older versions, such as `--apply`, stop with an error and do nothing.

## When an entry is never called safe

Each rule has a test. If a check fails or times out, the entry is kept.

- **Files:** changed, staged, untracked or gitignored files, or a file on disk marked skip-worktree or assume-unchanged, because Git hides edits to those.
- **Repositories inside it:** a nested repository, worktree or submodule at any depth, including under `node_modules`.
- **Linked folders:** a Windows junction at any depth.
- **Stashes:** a stash made on its branch, or an autostash. A stash that names no branch keeps every entry.
- **Unfinished operations:** a rebase, merge, cherry-pick, revert or bisect.
- **Commits:** a detached commit that is on no branch or remote branch, even if a tag holds it, or refs that exist only in that worktree.
- **Merges that are not confirmed:** this includes a branch that was deleted on the remote, and a repository with no default branch on `origin`. Pass `--allow-local-base` to compare with local `main` or `master` instead.
- **Moved folders:** a folder that is missing, unreadable, or belongs to another worktree.
- **In use:** locked, on the default branch, or the folder you are in.

A branch without a worktree is called safe only if its commits are on the default branch.

A squash merge is recognized when the default branch has contained the exact final version of every file the branch changed. If a file was merged with other edits, the entry is kept.

### What it cannot know

- **Whether someone is using a worktree.** A new worktree with no commits yet counts as merged and clean. `--check-orca` keeps worktrees that are open in Orca. For other tools, run `git worktree lock <path>` while they work.
- **What happened after the report.** Run it again just before you remove anything, and fetch first so the comparison is current.
- **Your shell.** Printed commands are quoted for PowerShell and Git Bash on Windows, and for POSIX shells such as `bash` elsewhere. In PowerShell on Linux or macOS, check the quotes before you paste.
- **Older versions of your commits.** Commits you amended or reset away can exist only in a worktree's HEAD log, which is deleted with the worktree. The report does not check for them.

## Git settings on Windows

```sh
git-worktree-accel audit .
```

`audit` compares 14 Git settings that can affect speed in large repositories and prints the `git config` commands to change them. It changes nothing. Gains were small and varied between runs when measured, so time `git status` in your own repository before and after.

<details>
<summary>The 14 settings</summary>

| Setting | Value | Effect |
|---|---|---|
| `core.fscache` | `true` | Reads and caches file metadata a directory at a time (Git for Windows) |
| `core.preloadIndex` | `true` | Compares the index with the filesystem in parallel |
| `core.untrackedCache` | `true` | Caches untracked-file scans, using directory mtimes |
| `core.fsmonitor` | `true` | Runs Git's file system monitor daemon (leave out with `--no-fsmonitor`) |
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

The effects are from Git's own documentation. Because of `feature.manyFiles`, Git older than 2.13 cannot read the index, and `git fsck` before 2.40 reports it as corrupted. To undo a setting, run `git config --local --unset <key>`.

</details>

`--defender-commands` also prints Windows Defender exclusion commands for you to review. An exclusion means Defender stops scanning that path, so use it only for code you trust.

## Options

- `--json` prints JSON.
- `--root <dir>` reports on every repository in a folder. You can also pass several paths.
- `--git-timeout <seconds>` sets the limit for each Git command. The default is 30.

Run `git-worktree-accel <command> --help` for the rest. `prune-orphans` still works and prints the same report as `doctor`.

The exit status is 0 when the report is complete, 1 when a check could not finish, and 2 for a removed or unknown option.

## Development

```sh
pip install -e ".[dev]"
python -m pytest -q
```

`tests/test_report_only.py` runs every command and option against a repository and checks that no file, ref, stash or worktree changed. `tests/test_safety_rules.py` has the tests for the rules above. Changes are listed in [CHANGELOG.md](CHANGELOG.md).

## License

MIT, copyright (c) 2026 Eric Caskey. See [LICENSE](LICENSE).
