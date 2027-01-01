<#
.SYNOPSIS
Generalized Windows NTFS Git worktree acceleration, audit, Defender preview,
and non-destructive benchmark wrapper.

.DESCRIPTION
Applies safe, repo-local NTFS Git performance settings, refreshes commit-graph
(with changed-path Bloom filters) and multi-pack-index when packfiles exist,
optionally prints copy-pasteable Windows Defender exclusion commands (never
executed automatically), and optionally runs a disposable detached worktree
benchmark under $env:TEMP.

Strictly non-destructive: never modifies working-tree files, branches, staged
index entries, or stashes, and never invokes reset, clean, prune, or checkout.

.PARAMETER Repos
One or more local repository paths (defaults to the current directory).

.PARAMETER AuditOnly
Inspect settings and indexes without modifying git config or writing indexes.

.PARAMETER NoFsmonitor
Skip setting core.fsmonitor=true.

.PARAMETER DefenderCommands
Include print-only Windows Defender exclusion commands in the output/receipt.

.PARAMETER Benchmark
Run a 3-sample git status and disposable detached worktree add/remove benchmark.

.PARAMETER BenchmarkRepo
Repository path to benchmark when -Benchmark is specified (defaults to the first
path in -Repos).

.PARAMETER ReceiptPath
Optional path to write the UTF-8 JSON receipt. An existing file is not
overwritten unless -Force is given.

.PARAMETER Force
Allow -ReceiptPath to overwrite an existing file.
#>
[CmdletBinding()]
param(
    [string[]]$Repos,
    [switch]$AuditOnly,
    [switch]$NoFsmonitor,
    [switch]$DefenderCommands,
    [switch]$Benchmark,
    [string]$BenchmarkRepo = '',
    [string]$ReceiptPath = '',
    [switch]$Force
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Get-TargetGitConfig {
    param(
        [switch]$ExcludeFsmonitor
    )
    $cfg = [ordered]@{
        'core.fscache'                           = 'true'
        'core.preloadIndex'                      = 'true'
        'core.untrackedCache'                    = 'true'
        'core.fsmonitor'                         = 'true'
        'feature.manyFiles'                      = 'true'
        'index.threads'                          = 'true'
        'gc.auto'                                = '0'
        'gc.writeCommitGraph'                    = 'true'
        'fetch.writeCommitGraph'                 = 'true'
        'maintenance.auto'                       = 'true'
        'maintenance.gc.enabled'                 = 'false'
        'maintenance.loose-objects.enabled'      = 'false'
        'maintenance.commit-graph.enabled'       = 'true'
        'maintenance.incremental-repack.enabled' = 'true'
    }
    if ($ExcludeFsmonitor) {
        $cfg.Remove('core.fsmonitor')
    }
    return $cfg
}

function Invoke-GitCommand {
    param(
        [Parameter(Mandatory = $true)]
        [string[]]$GitArgs
    )
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $lines = @(& git @GitArgs 2>&1 | ForEach-Object { "$_" })
        $exitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prev
    }
    return [pscustomobject]@{
        ExitCode = $exitCode
        Lines    = $lines
        Text     = ($lines -join "`n").Trim()
    }
}

function Resolve-GitCommonDir {
    param(
        [Parameter(Mandatory = $true)]
        [string]$RepoPath
    )
    $res = Invoke-GitCommand -GitArgs @('-C', $RepoPath, 'rev-parse', '--git-common-dir')
    if ($res.ExitCode -ne 0 -or [string]::IsNullOrWhiteSpace($res.Text)) {
        return $null
    }
    $raw = $res.Text.Trim()
    if ([System.IO.Path]::IsPathRooted($raw)) {
        return [System.IO.Path]::GetFullPath($raw)
    }
    return [System.IO.Path]::GetFullPath((Join-Path $RepoPath $raw))
}

function Get-DefenderExclusionPreview {
    param(
        [Parameter(Mandatory = $true)]
        [string[]]$Paths
    )
    $commands = New-Object System.Collections.Generic.List[string]
    $seen = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
    $uniquePaths = New-Object System.Collections.Generic.List[string]
    foreach ($p in $Paths) {
        if ([string]::IsNullOrWhiteSpace($p)) { continue }
        $full = [System.IO.Path]::GetFullPath($p)
        if ($seen.Add($full)) {
            $uniquePaths.Add($full)
            $escaped = $full.Replace("'", "''")
            $commands.Add("Add-MpPreference -ExclusionPath '$escaped'")
        }
    }
    foreach ($procName in @('git.exe', 'git-remote-https.exe', 'ssh.exe')) {
        $commands.Add("Add-MpPreference -ExclusionProcess '$procName'")
    }
    return [ordered]@{
        print_only        = $true
        elevated_required = $true
        paths             = @($uniquePaths.ToArray())
        commands          = @($commands.ToArray())
        note              = 'Print-only preview. Review and run manually in an elevated PowerShell prompt only for trusted local directories.'
    }
}

function Invoke-RepoTuning {
    param(
        [Parameter(Mandatory = $true)]
        [string]$RepoPath,
        [switch]$ReadOnly,
        [switch]$ExcludeFsmonitor
    )
    if (-not (Test-Path -LiteralPath $RepoPath)) {
        return [ordered]@{
            repo                    = $RepoPath
            status                  = 'skipped_absent'
            config                  = [ordered]@{}
            commit_graph_exists     = $false
            multi_pack_index_exists = $false
        }
    }

    $gitCommonDir = Resolve-GitCommonDir -RepoPath $RepoPath
    if (-not $gitCommonDir) {
        return [ordered]@{
            repo                    = $RepoPath
            status                  = 'error'
            error                   = 'not_a_git_repository'
            config                  = [ordered]@{}
            commit_graph_exists     = $false
            multi_pack_index_exists = $false
        }
    }

    $errors = New-Object System.Collections.Generic.List[string]
    $targetConfig = Get-TargetGitConfig -ExcludeFsmonitor:$ExcludeFsmonitor

    if (-not $ReadOnly) {
        foreach ($key in $targetConfig.Keys) {
            $val = $targetConfig[$key]
            $setRes = Invoke-GitCommand -GitArgs @('-C', $RepoPath, 'config', '--local', $key, $val)
            if ($setRes.ExitCode -ne 0) {
                $errors.Add("config_set_failed:$key`:$($setRes.Text)")
            }
        }
    }

    $readback = [ordered]@{}
    $matched = 0
    foreach ($key in $targetConfig.Keys) {
        $getArgs = if ($ReadOnly) { @('-C', $RepoPath, 'config', '--get', $key) } else { @('-C', $RepoPath, 'config', '--local', '--get', $key) }
        $getRes = Invoke-GitCommand -GitArgs $getArgs
        if ($getRes.ExitCode -eq 0) {
            $readback[$key] = $getRes.Text
            if ($getRes.Text.Trim().ToLowerInvariant() -eq $targetConfig[$key].ToLowerInvariant()) {
                $matched++
            }
        } else {
            $readback[$key] = $null
            if (-not $ReadOnly) {
                $errors.Add("config_readback_missing:$key")
            }
        }
    }

    $commitGraphAction = if ($ReadOnly) { 'audit_only' } else { 'skipped_no_commits' }
    if (-not $ReadOnly) {
        $revListRes = Invoke-GitCommand -GitArgs @('-C', $RepoPath, 'rev-list', '--all', '--max-count=1')
        if ($revListRes.ExitCode -eq 0 -and -not [string]::IsNullOrWhiteSpace($revListRes.Text)) {
            $cgRes = Invoke-GitCommand -GitArgs @('-C', $RepoPath, 'commit-graph', 'write', '--reachable', '--changed-paths')
            if ($cgRes.ExitCode -eq 0) {
                $commitGraphAction = 'written'
            } else {
                $commitGraphAction = 'error'
                $errors.Add("commit_graph_failed:$($cgRes.Text)")
            }
        }
    }

    $packDir = Join-Path $gitCommonDir 'objects\pack'
    $packFiles = @()
    if (Test-Path -LiteralPath $packDir) {
        $packFiles = @(Get-ChildItem -LiteralPath $packDir -Filter '*.pack' -ErrorAction SilentlyContinue)
    }

    $midxAction = if ($ReadOnly) { 'audit_only' } else { 'skipped_no_packs' }
    if (-not $ReadOnly -and $packFiles.Count -gt 0) {
        $midxRes = Invoke-GitCommand -GitArgs @('-C', $RepoPath, 'multi-pack-index', 'write')
        if ($midxRes.ExitCode -eq 0) {
            $midxAction = 'written'
        } else {
            $midxAction = 'error'
            $errors.Add("multi_pack_index_failed:$($midxRes.Text)")
        }
    }

    $cgSingle = Test-Path -LiteralPath (Join-Path $gitCommonDir 'objects\info\commit-graph')
    $cgChain = Test-Path -LiteralPath (Join-Path $gitCommonDir 'objects\info\commit-graphs\commit-graph-chain')
    $midxExists = Test-Path -LiteralPath (Join-Path $packDir 'multi-pack-index')

    $status = if ($errors.Count -gt 0) {
        'error'
    } elseif ($ReadOnly) {
        if ($matched -eq $targetConfig.Count) { 'tuned' } else { 'needs_tuning' }
    } else {
        'ok'
    }

    $entry = [ordered]@{
        repo                    = $RepoPath
        status                  = $status
        matched_count           = $matched
        total_settings          = $targetConfig.Count
        config                  = $readback
        commit_graph_action     = $commitGraphAction
        commit_graph_exists     = [bool]($cgSingle -or $cgChain)
        pack_count              = $packFiles.Count
        multi_pack_index_action = $midxAction
        multi_pack_index_exists = [bool]$midxExists
    }
    if ($errors.Count -gt 0) {
        $entry['errors'] = @($errors.ToArray())
    }
    return $entry
}

function Invoke-WorktreeBenchmark {
    param(
        [Parameter(Mandatory = $true)]
        [string]$RepoPath
    )
    if (-not (Test-Path -LiteralPath $RepoPath)) {
        return [ordered]@{
            repo             = $RepoPath
            status           = 'error'
            error            = 'benchmark_repo_absent'
            cleanup_verified = $true
        }
    }

    $headCheck = Invoke-GitCommand -GitArgs @('-C', $RepoPath, 'rev-parse', '--verify', '--quiet', 'HEAD')
    if ($headCheck.ExitCode -ne 0) {
        return [ordered]@{
            repo             = $RepoPath
            status           = 'error'
            error            = 'benchmark_repo_no_head'
            cleanup_verified = $true
        }
    }

    $statusRuns = New-Object System.Collections.Generic.List[double]
    for ($i = 0; $i -lt 3; $i++) {
        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        $stRes = Invoke-GitCommand -GitArgs @('-C', $RepoPath, 'status', '--porcelain')
        $sw.Stop()
        if ($stRes.ExitCode -ne 0) {
            return [ordered]@{
                repo             = $RepoPath
                status           = 'error'
                error            = "status_failed:$($stRes.Text)"
                cleanup_verified = $true
            }
        }
        $statusRuns.Add([math]::Round($sw.Elapsed.TotalMilliseconds, 2))
    }
    $sortedRuns = @($statusRuns.ToArray() | Sort-Object)
    $statusMedianMs = $sortedRuns[1]

    $guid = [guid]::NewGuid().ToString('N')
    $wtPath = Join-Path $env:TEMP ("wt-accel-bench-$guid")
    $addMs = $null
    $removeMs = $null
    $addExit = $null
    $removeExit = $null
    $benchError = $null

    try {
        $swAdd = [System.Diagnostics.Stopwatch]::StartNew()
        $addRes = Invoke-GitCommand -GitArgs @('-C', $RepoPath, 'worktree', 'add', '--detach', $wtPath, 'HEAD')
        $swAdd.Stop()
        $addExit = $addRes.ExitCode
        $addMs = [math]::Round($swAdd.Elapsed.TotalMilliseconds, 2)
        if ($addExit -ne 0) {
            $benchError = "worktree_add_failed:$($addRes.Text)"
        } else {
            $swRem = [System.Diagnostics.Stopwatch]::StartNew()
            $remRes = Invoke-GitCommand -GitArgs @('-C', $RepoPath, 'worktree', 'remove', $wtPath)
            $swRem.Stop()
            $removeExit = $remRes.ExitCode
            $removeMs = [math]::Round($swRem.Elapsed.TotalMilliseconds, 2)
            if ($removeExit -ne 0) {
                $benchError = "worktree_remove_failed:$($remRes.Text)"
            }
        }
    } finally {
        if (Test-Path -LiteralPath $wtPath) {
            $null = Invoke-GitCommand -GitArgs @('-C', $RepoPath, 'worktree', 'remove', '--force', $wtPath)
            if (Test-Path -LiteralPath $wtPath) {
                Remove-Item -LiteralPath $wtPath -Recurse -Force -ErrorAction SilentlyContinue
            }
        }
    }

    $existsAfter = Test-Path -LiteralPath $wtPath
    $cleanupVerified = (-not $existsAfter)
    if (-not $cleanupVerified -and -not $benchError) {
        $benchError = 'benchmark_temp_dir_remained'
    }

    $bench = [ordered]@{
        repo                  = $RepoPath
        status                = if ($null -eq $benchError) { 'ok' } else { 'error' }
        status_runs_ms        = @($statusRuns.ToArray())
        status_median_ms      = $statusMedianMs
        worktree_path         = $wtPath
        worktree_add_ms       = $addMs
        worktree_add_exit     = $addExit
        worktree_remove_ms    = $removeMs
        worktree_remove_exit  = $removeExit
        worktree_exists_after = [bool]$existsAfter
        cleanup_verified      = [bool]$cleanupVerified
    }
    if ($benchError) {
        $bench['error'] = $benchError
    }
    return $bench
}

if ($env:GIT_WORKTREE_ACCEL_TEST_MODE -eq '1') {
    return
}

# Check before changing anything, so a refused run has no side effects.
if (-not [string]::IsNullOrWhiteSpace($ReceiptPath) -and -not $Force) {
    $existingReceipt = [System.IO.Path]::GetFullPath($ReceiptPath)
    if (Test-Path -LiteralPath $existingReceipt) {
        [Console]::Error.WriteLine("Receipt already exists: $existingReceipt. Pass -Force to overwrite it.")
        exit 1
    }
}

[string[]]$targetRepos = if ($PSBoundParameters.ContainsKey('Repos') -and $null -ne $Repos -and $Repos.Count -gt 0) {
    @($Repos | ForEach-Object { $_ -split ',' } | ForEach-Object { $_.Trim() } | Where-Object { -not [string]::IsNullOrEmpty($_) })
} else {
    @((Get-Location).Path)
}

$repoResults = New-Object System.Collections.Generic.List[object]
$hasError = $false
foreach ($repoPath in $targetRepos) {
    $entry = Invoke-RepoTuning -RepoPath $repoPath -ReadOnly:$AuditOnly -ExcludeFsmonitor:$NoFsmonitor
    $repoResults.Add($entry)
    if ($entry['status'] -eq 'error') {
        $hasError = $true
    }
}

$defenderPreview = if ($DefenderCommands) {
    Get-DefenderExclusionPreview -Paths $targetRepos
} else {
    $null
}

$benchmarkResult = $null
if ($Benchmark) {
    $effectiveBenchRepo = if ([string]::IsNullOrWhiteSpace($BenchmarkRepo)) { @($targetRepos)[0] } else { $BenchmarkRepo }
    $benchmarkResult = Invoke-WorktreeBenchmark -RepoPath $effectiveBenchRepo
    if ($benchmarkResult['status'] -ne 'ok' -or -not $benchmarkResult['cleanup_verified']) {
        $hasError = $true
    }
}

$receipt = [ordered]@{
    schema           = 'git-worktree-accel.ps1.v1'
    timestamp        = (Get-Date -Format o)
    audit_only       = [bool]$AuditOnly
    repos            = @($repoResults.ToArray())
    defender_preview = $defenderPreview
    benchmark        = $benchmarkResult
}

$jsonText = $receipt | ConvertTo-Json -Depth 8
if (-not [string]::IsNullOrWhiteSpace($ReceiptPath)) {
    $resolvedOut = [System.IO.Path]::GetFullPath($ReceiptPath)
    $parentDir = Split-Path -Path $resolvedOut -Parent
    if ($parentDir -and -not (Test-Path -LiteralPath $parentDir)) {
        New-Item -ItemType Directory -Path $parentDir -Force | Out-Null
    }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($resolvedOut, $jsonText + "`n", $utf8NoBom)
}

Write-Output $jsonText
if ($hasError) {
    exit 1
}
exit 0
