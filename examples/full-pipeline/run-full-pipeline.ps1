#!/usr/bin/env pwsh
<#
.SYNOPSIS
  一条命令跑完 3 条内置示例（题号 1、2、3，Codex 与 Claude）。

.DESCRIPTION
  等价于：python -m eval_suite quickstart
  题集、评分资产、Judge 网关与模型请在 harness_config.toml（或本地配置）中配置好。
  额外参数会原样透传，例如：
    .\run-full-pipeline.ps1 --agents Codex
    .\run-full-pipeline.ps1 --mock-judge

.EXAMPLE
  .\run-full-pipeline.ps1

.EXAMPLE
  .\run-full-pipeline.ps1 --agents Codex
#>
$ErrorActionPreference = "Stop"

$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..\..")).Path
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"

Push-Location -LiteralPath $repoRoot
try {
    & python -m eval_suite quickstart @args
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
