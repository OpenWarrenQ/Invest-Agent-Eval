#!/usr/bin/env pwsh
<#
.SYNOPSIS
  Run one question through the full invest-agent-eval pipeline as a smoke test.

.DESCRIPTION
  Wraps `python -m eval_suite all --testset <path> --sample 1`.
  Any test set, scoring asset directory, or agent list you pass is used as-is;
  nothing internal is hard-coded.

.PARAMETER TestSet
  Path to a test set workbook (.xlsx). Required.

.PARAMETER ScoringRoot
  Optional path to a scoring asset package.

.PARAMETER Agents
  Optional comma-separated agent list, e.g. "Codex,Claude,OpenClaw-Codex".

.PARAMETER Sample
  Number of questions to run (default 1).

.PARAMETER MockJudge
  Use the placeholder judge (pipeline smoke test only; results are not publishable).

.EXAMPLE
  ./run-smoke.ps1 .\data\testset.xlsx

.EXAMPLE
  ./run-smoke.ps1 .\data\testset.xlsx .\data\scoring-assets "Codex,Claude,OpenClaw-Codex"

.EXAMPLE
  ./run-smoke.ps1 .\data\testset.xlsx -MockJudge
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [string]$TestSet,

    [Parameter(Position = 1)]
    [string]$ScoringRoot = "",

    [Parameter(Position = 2)]
    [string]$Agents = "",

    [int]$Sample = 1,

    [switch]$MockJudge
)

$ErrorActionPreference = "Stop"

$cliArgs = @("-m", "eval_suite", "all", "--testset", $TestSet, "--sample", "$Sample")
if ($ScoringRoot) { $cliArgs += @("--scoring-root", $ScoringRoot) }
if ($Agents)      { $cliArgs += @("--agents", $Agents) }
if ($MockJudge)   { $cliArgs += "--mock-judge" }

Write-Host "python $($cliArgs -join ' ')"
python @cliArgs
exit $LASTEXITCODE