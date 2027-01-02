# git-worktree-accel

[![CI](https://github.com/CaskeyCoding/git-worktree-accel/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/CaskeyCoding/git-worktree-accel/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

If you run several coding agents (Claude Code, Codex, Cursor, Orca) in parallel Git worktrees, they leave worktrees behind, and it is hard to tell which ones still hold work. `git-worktree-accel` tells you which are safe to remove, why, and the exact Git commands to run.

**It is report-only.** It never deletes, moves or changes anything in a repository, and it has no option that does. You run the commands yourself. It does contact `origin`, with `git ls-remote`, to check that what it says about merges is current. It does not fetch.

```console
$ git-worktree-accel doctor .
Git worktree report (nothing was changed; this tool never runs the commands it prints)

Repository: C:\demo\shop
  Main checkout: main, up to date, 0 changed file(s)
  Compared with: origin/main, confirmed with the remote just now
  Safe to remove: 2 of 6

  SAFE worktree C:/demo/claude/fix-login (claude-code)
    branch: claude/fix-login
    why: merged into origin/main; no changed, staged, untracked or ignored files found; check that no agent is using it, because one that has just started there looks the same
    to remove it:
      git -C C:/demo/shop worktree remove C:/demo/claude/fix-login
      git -C C:/demo/shop branch -d claude/fix-login

  SAFE worktree C:/demo/codex/add-search (codex)
    branch: codex/add-search
    why: squash-merged: every changed file is on origin/main; no changed, staged, untracked or ignored files found (the branch is kept, because git branch -d would refuse it); check that no agent is using it, because one that has just started there looks the same
    to remove it:
      git -C C:/demo/shop worktree remove C:/demo/codex/add-search

  KEEP worktree C:/demo/claude/new-api (claude-code)
    branch: claude/new-api
    why: not confirmed as merged into origin/main
    to look closer or save work:
      git -C C:/demo/claude/new-api status --ignored
      git -C C:/demo/shop log --oneline refs/remotes/origin/main..refs/heads/claude/new-api

  KEEP worktree C:/demo/claude/retry (claude-code)
    branch: claude/retry
    why: 1 earlier commit(s) are on no local branch or confirmed remote branch, only in its history
      cd3d579a7e5f6780ea086f58a1b1fa07178995f7
    to look closer or save work:
      git -C C:/demo/shop log --oneline --no-walk cd3d579a7e5f6780ea086f58a1b1fa07178995f7
      git -C C:/demo/claude/retry status --ignored

  KEEP worktree C:/demo/codex/spike
    why: commit 9e4e93c0496712982232fb52912de3ac621903d4 is not on any local branch or confirmed remote branch
    why: not confirmed as merged into origin/main
    to look closer or save work:
      git -C C:/demo/shop branch rescue-9e4e93c04967 9e4e93c0496712982232fb52912de3ac621903d4
      git -C C:/demo/codex/spike status --ignored
      git -C C:/demo/shop log --oneline refs/remotes/origin/main..9e4e93c0496712982232fb52912de3ac621903d4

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
- **Stashes:** any stash in the repository keeps every entry, because Git does not record which worktree made it. An autostash keeps the worktree it is in.
- **Unfinished operations:** a rebase, merge, cherry-pick, revert, bisect or notes merge, including one that will return to the branch or move it.
- **Commits that would lose their last reference:** a detached commit, or an earlier commit in the worktree's or branch's log, that is on no local branch or confirmed remote branch. Amending, resetting, rebasing, or committing on a detached HEAD and switching away all leave such commits. A tag does not count. Refs that exist only in that worktree also keep it.
- **Merges that are not confirmed:** the branch is not on the remote's default branch, or `origin` could not confirm it. The tool asks `origin` each time. If it is offline, not configured, slow to answer, or has moved on since your last fetch, nothing is called safe. A branch that was deleted on the remote does not count as merged.
- **Moved folders:** a folder that is missing, unreadable, or belongs to another worktree.
- **In use:** locked, on the default branch, or the folder you are in.
- **Storage it cannot check:** a worktree with a split index, or a repository that stores refs as reftable.

A branch without a worktree is called safe only if its commits are on the default branch.

A squash merge is recognized when the default branch has contained the exact final version of every file the branch changed. If a file was merged with other edits, the entry is kept.

### When no command is printed

A command is printed only if the repository path, worktree path and branch name use letters A to Z, digits, spaces and `. _ - / \ :`, with no name starting with a dash. With any other character, such as a quote, `$` or an accented letter, a shell could read the command differently. The report then gives its judgement and the reason, and you remove the entry by hand.

The commands that are printed work in PowerShell, Git Bash and POSIX shells.

### What it cannot know

- **Whether someone is using a worktree.** A new worktree with no commits yet counts as merged and clean, so an agent that has just started there would lose its folder. The report says this on every safe worktree. `--check-orca` keeps worktrees that are open in Orca. For other tools, run `git worktree lock <path>` while they work.
- **What happened after the report.** Run it again just before you remove anything.
- **Edits that Git itself misses.** If a file's size and timestamp are both unchanged, Git does not see the edit, and neither does this report.
- **Settings for one worktree.** `git config --worktree` values are deleted with the worktree. The report does not check for them.

## Git settings on Windows

```sh
git-worktree-accel audit .
```

`audit` compares 14 Git settings that can affect speed in large repositories and prints the commands to change them: `git config`, and if needed `git commit-graph write` and `git multi-pack-index write`. It changes nothing. Gains were small and varied between runs when measured, so time `git status` in your own repository before and after.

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

## Options

- `--json` prints JSON.
- `--root <dir>` reports on every repository in a folder. You can also pass several paths.
- `--git-timeout <seconds>` sets the limit for each Git command, including the question to `origin`. The default is 30.
- `--check-orca` runs the Orca command line from your `PATH`, or the program named by the `ORCA_CLI_COMMAND` environment variable.

Git, the helpers it starts (such as `ssh`) and Orca are never run from the current folder or from the repository being checked, even if `PATH` includes it.

Run `git-worktree-accel <command> --help` for the rest. `prune-orphans` still works and prints the same report as `doctor`.

The exit status is 0 when the report is complete, 1 when a check could not finish or no repository was found, and 2 for a removed or unknown option. If only `origin` could not be asked, the status is still 0 and every entry is kept.

## Development

```sh
pip install -e ".[dev]"
python -m pytest -q
```

`tests/test_report_only.py` runs every command and option against a repository and checks that no file, ref, stash or worktree changed. `tests/test_safety_rules.py` has the tests for the rules above. Changes are listed in [CHANGELOG.md](CHANGELOG.md).

## License

MIT, copyright (c) 2026 Eric Caskey. See [LICENSE](LICENSE).
