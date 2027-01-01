# Changelog

## 0.1.2 (unreleased)

Version 0.1.1 was not released. Its documentation changes are included here.

### Fixed: work that could be lost

- `prune-orphans --apply --remove-merged` no longer deletes a worktree where a
  file on disk is marked skip-worktree or assume-unchanged. Git hides edits to
  those files, so the worktree looked clean. It is now reported as dirty.
- It no longer deletes a worktree that holds gitignored files, such as `.env`.
  It refuses that worktree, prints the number of files and the first 10 paths,
  continues with the others, and exits with status 1. A dry run prints the same
  list and exits with status 0.
- Untracked files count as changes even when `status.showUntrackedFiles` is set
  to `no`.
- `prune-orphans --apply` no longer clears an entry that holds the only
  reference to a commit. It refuses that entry and prints the commit id.

### Fixed: reporting

- A Git command that runs too long is reported for that worktree or repository
  instead of ending with a traceback, and its child processes are stopped.
- A removal that stops part way or leaves the folder behind is reported as
  `incomplete` with the number of files left. Before, it could be reported as
  `done`.
- A worktree with a junction at any depth is refused, because Git would leave
  its folder behind. Before, only junctions near the top that Git listed were
  found.
- `bench --repo` clears its temporary worktree and Git entry after a timeout.
- `doctor` exits with status 1 if the status of a worktree could not be read.
- The PowerShell script no longer overwrites an existing `-ReceiptPath` file.
- The README install commands now install from GitHub. The previous ones failed
  because the package is not on PyPI.

### Added

- `--include-ignored` allows `--remove-merged` to delete gitignored files.
- `--prune-unreachable` allows clearing an entry that holds the only reference
  to a commit.
- `--git-timeout` on every command. The default is 30 seconds for reads and 10
  minutes for writes. Before, it was 30 seconds for both.
- `-Force` on the PowerShell script, to overwrite a receipt.

### Changed

- `prune-orphans` reports one `prune_metadata` action per entry instead of one
  for all entries. Actions have new `commit`, `lost_file_count` and `lost_files`
  fields, and the new statuses `refused` and `incomplete`.
- The README leads with finding and cleaning up leftover worktrees, and lists
  every command that deletes or overwrites something.
- The benchmark table is replaced by one `git status` measurement against stock
  Git for Windows settings. `git worktree add` and `git worktree remove` did not
  get reliably faster.

## 0.1.0 (2026-12-30)

- First release: `audit`, `apply`, `doctor`, `prune-orphans` and `bench`
  commands, plus an optional PowerShell script.
