#!/usr/bin/env bash
# 一条命令跑完 3 条内置示例（题号 1、2、3，Codex 与 Claude）。
# 等价于：python -m eval_suite quickstart
# 题集、评分资产、Judge 网关与模型请在 harness_config.toml（或本地配置）中配置好。
# 额外参数会原样透传，例如：./run-full-pipeline.sh --agents Codex
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd "$script_dir/../.." && pwd)"

export PYTHONIOENCODING="utf-8"
export PYTHONUTF8="1"

cd "$repo_root"
exec python -m eval_suite quickstart "$@"
