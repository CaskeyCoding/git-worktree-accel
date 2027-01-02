# Changelog

## 0.2.0 (unreleased)

**Breaking: the tool is now report-only.** It never deletes or changes anything
in a repository. It lists what is safe to remove and prints the Git commands.

**If you use 0.1.0, do not run `prune-orphans --apply`.** It can delete work that
was not safe to delete: gitignored files such as `.env`, edits to files marked
skip-worktree or assume-unchanged, and the only reference to a commit.

### Removed

- The `apply` and `bench` commands, and the PowerShell script.
- The options `--apply`, `--remove-merged`, `--dry-run`, `--skip-commit-graph`,
  `--skip-midx`, `--allow-local-base`, `--defender-commands` and
  `--no-process-exclusions`. These, and `--force`, `--yes`, `--include-ignored` and
  `--prune-unreachable`, now stop with a one-line message and exit status 2.
- The README's speed figures, which could not be reproduced reliably.

### Changed

- `doctor` gives a judgement, the reasons and the exact Git commands for each
  worktree, and for each branch without a worktree. `prune-orphans` prints the
  same report.
- `audit` prints the commands instead of `apply` running them.
- `doctor` asks `origin` for its branches with `git ls-remote`. If `origin` cannot
  confirm the local copy of its default branch, nothing is called safe.
- Any stash in the repository keeps every entry.
- An entry is kept if removing it would drop the last reference to a commit,
  including amended and reset commits that only a log remembers.
- No command is printed if a path or branch name has a character outside a short
  list (letters A to Z, digits, spaces and `. _ - / \ :`).
- A check that fails or times out means the entry is not called safe.
- Squash merges are recognized for branches with several commits, without
  writing objects to the repository.
- JSON output uses the new schemas `git-worktree-accel.doctor.v2` and
  `git-worktree-accel.audit.v2`.

### Fixed

- `doctor` could write objects, start the fsmonitor daemon, and run filters that
  the repository configures. It no longer does.
- On Windows, a `git.exe`, `git.bat` or `git.cmd` in the current folder could run
  instead of Git. Programs are no longer looked up there or in the repository.
- Inherited variables such as `GIT_DIR` and `GIT_WORK_TREE` no longer make the
  tool report on a different repository.
- Paths outside ASCII no longer crash the report on a Windows console.
- Running `doctor` in a linked worktree no longer labels it as the main checkout.
- The README install commands now install from GitHub. The previous ones failed
  because the package is not on PyPI.

### Added

- `--git-timeout`.

## 0.1.0 (2026-12-30)

- First release. **Do not use its `prune-orphans --apply` command;** see 0.2.0.
