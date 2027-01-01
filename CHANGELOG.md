# Changelog

## 0.1.1 (unreleased)

Documentation and metadata only. Command behavior is unchanged.

### Fixed

- Install commands in the README now install from GitHub. The previous ones
  failed because the package is not on PyPI.
- The PowerShell benchmark example now passes `-AuditOnly`, so it no longer
  changes the repository's Git config.

### Changed

- The README leads with finding and cleaning up leftover worktrees, with
  captured output.
- The benchmark table is replaced by one `git status` measurement against stock
  Git for Windows settings. The README now states that `git worktree add` and
  `git worktree remove` did not get reliably faster.
- The package and `--help` descriptions match the README.

### Documented

- `prune-orphans --apply --remove-merged` deletes gitignored files, such as
  `.env`, along with the worktree.
- `doctor` can add unreferenced objects to `.git/objects`, and should be run
  from the main checkout.
- `feature.manyFiles` affects compatibility with older Git versions.

## 0.1.0 (2026-12-30)

- First release: `audit`, `apply`, `doctor`, `prune-orphans` and `bench`
  commands, plus an optional PowerShell script.
