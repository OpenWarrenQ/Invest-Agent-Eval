#!/usr/bin/env bash
# Run one question through the full invest-agent-eval pipeline as a smoke test.
# Wraps `python -m eval_suite all --testset <path> --sample 1`.
# Nothing internal is hard-coded.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: run-smoke.sh <testset.xlsx> [scoring-root] [agents] [options]

Options:
  --sample N     Number of questions to run (default 1)
  --mock-judge   Use the placeholder judge (pipeline smoke test only)
  -h, --help     Show this help

Examples:
  ./run-smoke.sh ./data/testset.xlsx
  ./run-smoke.sh ./data/testset.xlsx ./data/scoring-assets "Codex,Claude,OpenClaw-Codex"
  ./run-smoke.sh ./data/testset.xlsx --mock-judge
EOF
}

testset=""
scoring_root=""
agents=""
sample=1
mock_judge=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --sample)
      sample="$2"
      shift 2
      ;;
    --mock-judge)
      mock_judge=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      if [[ -z "$testset" ]]; then
        testset="$1"
      elif [[ -z "$scoring_root" ]]; then
        scoring_root="$1"
      elif [[ -z "$agents" ]]; then
        agents="$1"
      else
        echo "Unknown argument: $1" >&2
        usage
        exit 2
      fi
      shift
      ;;
  esac
done

if [[ -z "$testset" ]]; then
  usage
  exit 2
fi

cli_args=("-m" "eval_suite" "all" "--testset" "$testset" "--sample" "$sample")
if [[ -n "$scoring_root" ]]; then
  cli_args+=("--scoring-root" "$scoring_root")
fi
if [[ -n "$agents" ]]; then
  cli_args+=("--agents" "$agents")
fi
if [[ "$mock_judge" -eq 1 ]]; then
  cli_args+=("--mock-judge")
fi

echo "python ${cli_args[*]}"
exec python "${cli_args[@]}"