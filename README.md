# Invest-Agent-Eval

**English** | [简体中文](README.zh-CN.md)

> **Invest-Agent-Eval** — Reliable Evaluation of AI Agents for Investment Research: A Framework for Performance and Validity Assessment
>
> An end-to-end, reliability-oriented evaluation toolchain for investment research agents. It dispatches the same test set to multiple agents / agent runtimes, captures traces, performs deterministic validation and dual-judge scoring, and applies process-quality and release gates before producing auditable Excel / HTML reports.

[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)

The repository contains the evaluation engine and ships with a **minimal runnable example for three tasks: LEG-017, LEG-019, and LEG-027**. The test-set workbook and frozen scoring assets are under [`examples/quickstart/`](examples/quickstart/README.md). After cloning the code, installing Python and Codex / Claude, and configuring the Judge gateway and models, a single command runs the full trace → LLM Judge → Excel / HTML report workflow. Production test sets, complete scoring assets, traces, reports, and credentials must still be prepared separately.

---

## Table of Contents

- [Overview](#overview)
- [Paper and Citation](#paper-and-citation)
- [Key Capabilities](#key-capabilities)
- [Evaluation Framework](#evaluation-framework)
- [Requirements](#requirements)
- [Installation](#installation)
- [Five-Minute Quick Start](#five-minute-quick-start)
- [Three Quick-Start Examples](#three-quick-start-examples)
- [Repository Structure](#repository-structure)
- [Input Assets](#input-assets)
  - [Test-Set Workbook](#test-set-workbook)
  - [Scoring Asset Bundle](#scoring-asset-bundle)
- [Configuration](#configuration)
  - [Precedence](#precedence)
  - [Configuration File](#configuration-file)
  - [Judge LLM Configuration (Required Reading)](#judge-llm-configuration-required-reading)
  - [Environment Variables](#environment-variables)
- [Command Line](#command-line)
  - [Command Overview](#command-overview)
  - [Common Options](#common-options)
- [Usage](#usage)
  - [End-to-End Run](#end-to-end-run)
  - [Staged Runs](#staged-runs)
  - [Batching, Repair, and Merge](#batching-repair-and-merge)
  - [Evaluation, Comparison, Consistency, and Gates](#evaluation-comparison-consistency-and-gates)
  - [Human Adjudication and Manually Corrected Reports](#human-adjudication-and-manually-corrected-reports)
  - [Running a Runner Independently](#running-a-runner-independently)
- [Output Directory and Artifacts](#output-directory-and-artifacts)
- [Adding an Agent / Harness Adapter](#adding-an-agent--harness-adapter)
- [Development, Self-Checks, and Troubleshooting](#development-self-checks-and-troubleshooting)
- [Security and Compliance](#security-and-compliance)
- [License](#license)
- [Contributing](#contributing)

---

## Overview

`Invest-Agent-Eval` is a reproducible, comparative evaluation framework for investment research agents. It addresses the challenge of **fair comparison** when the same set of tasks is given to different agents:

1. **Synchronized task dispatch**: The same task is sent to every platform under evaluation within the same time window, preventing the situation where whichever agent runs first receives fresher market data.
2. **Unified evaluation criteria**: Every platform uses the same test set, the same scoring assets, and the same judge or judge panel.
3. **Layered evaluation**: Result quality (Layer 1), process quality (Layer 2), and admission / validity gates (Layer 3) are assessed separately.
4. **Reproducibility**: Batch inputs are frozen, random seeds are fixed, and Judge outputs can be cached and reused.
5. **Auditability**: The batch directory records frozen configuration sources, versions, an audit page, and end-to-end logs.
6. **Offline report regeneration**: The reporting stage reads only persisted intermediate artifacts and never calls a model again.

The repository includes the test set and minimal scoring assets for the three-task example, but **does not provide a Judge gateway, API keys, or login credentials for platforms under evaluation**. To run the example, configure only the Judge gateway, models, and agents. When using your own test set, replace the test-set and scoring-asset paths under `[paths]`.

> For details on pipeline stages, data contracts, and module responsibilities, see [docs/evaluation-pipeline.md](docs/evaluation-pipeline.md).

## Paper and Citation

**Invest-Agent-Eval** is the companion code implementation for the paper **Reliable Evaluation of AI Agents for Investment Research: A Framework for Performance and Validity Assessment**. The paper proposes an agent evaluation framework for investment research tasks that evaluates result quality separately from execution-process quality. It combines task-specific scoring criteria, deterministic validators, independent LLM Judges, and evaluation-validity checks to identify reliability issues in evaluation inputs, reference information, supporting evidence, and scoring outputs.

- Paper page: [https://arxiv.org/abs/2611.22338](https://arxiv.org/abs/2611.22338)
- PDF: [https://arxiv.org/pdf/2611.22338](https://arxiv.org/pdf/2611.22338)
- Authors: Dongnuan Tian, Yan Yu, Yangfan Liu, Wenjun Tang, Junting Kan, Xiang Wang, Sicong Liu, Yangyang Zhang, Shuanghong Li

If you use this framework in this project or in related research, please cite:

```bibtex
@misc{tian2026reliableevaluation,
  title         = {Reliable Evaluation of AI Agents for Investment Research: A Framework for Performance and Validity Assessment},
  author        = {Dongnuan Tian and Yan Yu and Yangfan Liu and Wenjun Tang and Junting Kan and Xiang Wang and Sicong Liu and Yangyang Zhang and Shuanghong Li},
  year          = {2026},
  eprint        = {2611.22338},
  archivePrefix = {arXiv},
  primaryClass  = {cs.AI},
  url           = {https://arxiv.org/abs/2611.22338}
}
```

## Key Capabilities

| Capability | Description |
| --- | --- |
| Multi-platform orchestration | Dispatch the same test set to multiple registered platforms, or run a single-platform, single-task smoke test |
| Multi-test-set merging | Merge multiple `.xlsx` test sets, in order, into one batch and one ranking |
| Test-set sampling | Select the first N tasks, specific original task numbers, or a seeded random sample |
| Dynamic Gold | Dispatch a Gold generator to answer alongside the candidates, providing a same-batch reference for correctness dimensions |
| Dual-judge consensus | Layer 1A uses dual anonymous LLM Judges by default and synthesizes their agreement |
| Blind multi-answer comparison | Layer 1B performs anonymous, single-blind pairwise comparison based only on relative quality, without producing absolute scores |
| Consistency review | Layer 1C detects scoring anomalies without changing any scores |
| Process quality | Layer 2 evaluates functional paths, failure recovery, and execution efficiency |
| Release gates | Layer 3A admission, Layer 3B validity, and release gating |
| Human adjudication | Generate an adjudication queue that is confirmed by a human and then read by the scoring layer |
| Manually corrected reports | Read human-correction workbooks, recompute, and generate separate HTML reports without modifying the original results |
| Reproducible cache | Judge outputs are cached across batches; use `--refresh-judge` to force recomputation |
| Standalone runners | Each platform's trace-collection script can run independently |

## Evaluation Framework

### Layer 1 — Result Quality

| Dimension ID | Name | Description |
| --- | --- | --- |
| `L1_CORRECTNESS` | Correctness | Whether entities, facts, numbers, periods, units, sets, and calculations are correct |
| `L1_COVERAGE` | Coverage | Whether the user's request and the key delivery scope are substantially completed |
| `L1_EVIDENCE` | Evidence quality | Whether key claims have reliable, locatable, time-valid, and content-supporting evidence |
| `L1_RESEARCH` | Research analysis quality | Comparison, mechanism explanation, reasoning, counterexamples, and treatment of uncertainty |
| `L1_DELIVERABLE` | Deliverable quality | Whether the body text, tables, documents, and files are complete, readable, and usable |
| `L1_MULTITURN` | Multi-turn interaction | Inheritance and completion of multi-turn context, correction requests, and persistent constraints |

### Layer 1B — Anonymous Blind Multi-Answer Comparison

Candidate answers to the same task are anonymized as `C01` / `C02` / ... . A comparison judge determines only relative quality; it does not read absolute scores and does not convert rankings into scores.

### Layer 1C — Scoring Consistency Review

After the first-round comparison conclusions are sealed, the system reads the absolute scores and comparison conclusions back and checks whether both use the same measuring stick. This layer **only detects anomalies and does not modify any scores**.

### Layer 2 — Process Quality

| Dimension ID | Name | Description |
| --- | --- | --- |
| `L2_FUNCTIONAL_PATH` | Functional path | Whether tools, parameters, required result nodes, and the event chain complete effectively |
| `L2_RECOVERY` | Failure recovery | Validation, anomaly detection, retries, replanning, recovery, and disclosure of gaps |
| `L2_EFFICIENCY` | Execution efficiency | Latency, tokens, cost, and resource usage under comparable conditions |

Layer 2 is a **process dimension** and does not directly affect the user-facing result ranking (see `eval_suite/core/layers.py`).

### Layer 3 — Gates

- **Layer 3A Admission**: Determines whether a batch meets the basic conditions for scoring and comparison (assets, contracts, runlogs, and so on).
- **Layer 3B Validity**: Determines whether the scoring itself is trustworthy and reports the release-gate status.

### Human Adjudication and Three Perspectives

- **Human adjudication (`adjudicate`)**: Generates an adjudication queue and asks a human to confirm HardGate candidates. Adjudication records are inputs to the scoring layer, not after-the-fact patches.
- **Three-perspective reports (P0 / P1 / P2)**: `tri-report` reads two human-correction workbooks, recomputes results from the P0 / P1 / P2 perspectives, and generates separate HTML reports.

## Requirements

- **Python 3.11+** (Python 3.12 has been tested and works)
- Operating system: Windows / Linux / macOS. Some runners depend on locally installed clients (see each runner's documentation).
- Test-set workbook and scoring assets: The three-task example is included; see [Input Assets](#input-assets). To use your own data, replace them with the same structure.
- Judge gateway: A service compatible with the OpenAI `chat/completions` protocol.
- Platforms under evaluation: Provide access credentials in the manner required by each platform (environment variables or arguments).

The only core runtime dependency is `openpyxl`; Office document parsing, YAML, zstd, and similar features are optional dependencies.

## Installation

Using a virtual environment is recommended:

```bash
python -m venv .venv
# Windows
.\.venv\Scripts\Activate.ps1
# Linux / macOS
source .venv/bin/activate

python -m pip install --upgrade pip
pip install -e .
```

You can also install only the runtime dependencies:

```bash
pip install -r requirements.txt
```

Install optional dependencies as needed:

```bash
pip install -e ".[office]"    # python-docx / python-pptx / pypdf
pip install -e ".[yaml,zstd]" # PyYAML / zstandard
pip install -e ".[dev]"       # pytest / ruff
```

After installation, two equivalent entry points are available:

```bash
python -m eval_suite <command>
invest-agent-eval <command>
```

From the repository root, you can also use the compatibility entry point directly, without installation:

```bash
python run_harness_eval.py <command>
```

## Five-Minute Quick Start

The repository already includes the test set and scoring assets for the three-task example, and their default paths are configured in `harness_config.toml`. You only need three steps: prepare the environment, configure the Judge and agents, and run one command. The command below sends tasks 1, 2, and 3 to both Codex and Claude and runs the complete trace → LLM Judge → Excel / HTML report workflow.

### 1. Install

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -e .
```

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -e .
```

You also need to install and sign in to the agents under evaluation: Codex CLI and Claude Code. Both must be executable directly from the current terminal:

```powershell
codex --version
claude --version
```

If only one is installed, use `--agents Codex` or `--agents Claude` to narrow the run to a single platform.

### 2. Configure the Judge and API Key

The test set and scoring assets already point to `examples/quickstart/` and usually do not need to be changed. Configure the Judge gateway, models, and API key:

```powershell
$env:HARNESS_EVAL_API_KEY = "your-api-key"
```

At a minimum, fill in the following items in `harness_config.toml`. You can also copy it to `harness_config.local.toml` and edit that file; local configuration is ignored by `.gitignore`:

| Configuration item | Value |
| --- | --- |
| `[llm] base_url` | Judge gateway address, up to but not including `/chat/completions`; the path prefix is customizable |
| `[[judge.models]] candidates` | Model IDs actually available on the gateway; J1 and J2 must use different model families |
| `[[comparison.models]] candidates` | Model ID for the Layer 1B blind-comparison judge |

**Both the gateway path and model names are customizable.** `base_url` may point to a cloud, internal-network, or locally deployed gateway; the names in `candidates` must be replaced with IDs that the gateway actually accepts. After changing model names, also check `[llm.model_timeouts]`, `[llm.comparison_timeouts]`, `[pricing.judge.*]`, and `[llm.model_extra_body.*]`. The API key is read only from `HARNESS_EVAL_API_KEY` (falling back to `OPENAI_API_KEY`); never write it into a configuration file.

The gateway address can also be overridden directly with an environment variable:

```powershell
$env:HARNESS_EVAL_BASE_URL = "https://your-gateway.example.com/custom/openai/v1"
```

```bash
export HARNESS_EVAL_BASE_URL="https://your-gateway.example.com/custom/openai/v1"
```

### 3. Self-Check

```powershell
python -m eval_suite selftest
```

Continue only after all Judge probes succeed and `healthy = True` is printed. If no Judge gateway is available yet, you can skip this and use `--mock-judge` to validate the pipeline only; such results are not publishable.

### 4. Run All Three Examples with One Command

```powershell
python -m eval_suite quickstart
```

`quickstart` is equivalent to:

```text
python -m eval_suite all --select 1,2,3 --agents Codex,Claude \
  --no-gold --gold-source none --timeout 1800
```

You can also use the wrapper script; the effect is identical:

```powershell
.\examples\full-pipeline\run-full-pipeline.ps1
```

```bash
./examples/full-pipeline/run-full-pipeline.sh
```

Common variants:

```powershell
python -m eval_suite quickstart --agents Codex     # Run Codex only
python -m eval_suite quickstart --mock-judge       # Skip the Judge and validate the pipeline only
python -m eval_suite quickstart --help             # View the preset
```

Dynamic Gold is disabled by default in `quickstart`, so Claude or any other agent's answer is never automatically treated as ground truth. To use dynamic Gold, explicitly specify the generating platform, for example `--gold-harness Codex --gold-source auto`.

When dynamic Gold is disabled, P1 scores are still produced normally, but some HardGates enter human adjudication as specified by the protocol, and the release gate may show `HOLD`. This is a gate policy outcome, not a run failure. When formally publishable scores are required, explicitly enable dynamic Gold and complete human adjudication.

## Three Quick-Start Examples

The three examples are the **first three tasks** of the original Smoke12 test set. The repository already includes a trimmed three-task workbook and minimal scoring assets, so the full 12-task Excel file does not need to be uploaded:

| Example | task_id | Task | Task type | Agents under evaluation |
| --- | --- | --- | --- | --- |
| Example 1 | `LEG-017` | Latest share price of Hundsun Technologies | Real-time quote lookup | Codex + Claude |
| Example 2 | `LEG-019` | Dividend history of China Merchants Energy Shipping (601872) | Corporate-action lookup | Codex + Claude |
| Example 3 | `LEG-027` | A-share trailing P/E screen (PE > 0 and < 20; exclude ST / suspended / missing; disclose truncation) | Whole-market screen | Codex + Claude |

`quickstart` runs all of them at once. Each task is answered once by Codex and once by Claude, for six cells in total. Every example follows the complete workflow:

```text
Read test set → synchronized batch trace collection → automatic repair
              → compile scoring assets → dual-judge LLM evaluation
              → Layer 1B blind comparison → process-quality and admission checks
              → Excel / HTML reports
```

### Inputs

- Python 3.11+ with `pip install -e .` already executed;
- Codex CLI and Claude Code installed and signed in (use `--agents` if running only one platform);
- Test set: `examples/quickstart/testset/smoke3.xlsx` (configured by default);
- Scoring assets: `examples/quickstart/scoring-assets/01_FROZEN_ASSET` (configured by default);
- Judge gateway, Judge models, and comparison model configured, and `HARNESS_EVAL_API_KEY` set.

> Why only three tasks? The task text and task cards are in `smoke3.xlsx`, while scoring rules, Gold references, and HardGates are in `01_FROZEN_ASSET`; the evaluation engine reads only these two locations. The full 12-task original test set does not need to be committed. To use your own test set, override them with `--testset` / `--scoring-root`.

### Outputs

After running `python -m eval_suite quickstart` from the repository root, each batch's artifacts are placed under `eval_out/<batch>/`:

```text
eval_out/<batch>/
├── 01_traces/                        # Platform traces
├── 03_compiled_assets/               # Scoring packages and process contracts
├── 04_runlogs/                       # Normalized run records
├── 05_evaluation/
│   ├── quickstart_summary.md         # Three tasks × two platforms, P1 summary
│   └── platform_summary.json         # Platform summary
├── 06_reports/
│   ├── *_evaluation_results.xlsx     # Excel details
│   └── *_main_report.html            # Main HTML report
└── logs/                             # End-to-end logs
```

The terminal also prints the P1 scores for three tasks × two platforms and gives the path to the summary file. `eval_out/` is ignored by `.gitignore`. For detailed options, configuration precedence, and staged usage, see [Command Line](#command-line) and [Configuration](#configuration).

For reference results from an actual run, see [`examples/full-pipeline/results/summary.md`](examples/full-pipeline/results/summary.md); a machine-readable version is available at [`summary.json`](examples/full-pipeline/results/summary.json).

## Repository Structure

```text
invest-agent-eval/
├── eval_suite/                       # Evaluation engine (Python package grouped by pipeline stage)
│   ├── cli.py                        # CLI entry point and all subcommands
│   ├── pipeline.py                   # Cross-stage orchestrator (batch/compile/evaluate/report)
│   ├── core/                         # Configuration, metric vocabulary, LLM client, audit log, cost
│   ├── ingest/                       # Test-set parsing, asset ingestion, scoring-pack compilation, runlog normalization
│   ├── gold/                         # Dynamic Gold, independent re-derivation, field-level Gold comparison
│   ├── layer1/                       # Dual judges, deterministic validation, metrics, blind comparison, consistency
│   ├── layer2/                       # Process contracts, process quality, failure profiles
│   ├── layer3/                       # Admission, validity, human adjudication
│   ├── scoring/                      # Synthesis, weights, HardGate, perspectives
│   └── report/                       # Excel / HTML / three-perspective / manual-correction reports
├── runners/                          # Standalone trace-collection scripts for each platform under evaluation
├── examples/                         # Runnable end-to-end pipeline examples (trace → Judge → report)
│   ├── quickstart/                   # Three-task workbook + minimal scoring assets (LEG-017/019/027)
│   └── full-pipeline/                # Wrapper scripts for running all three tasks with Codex/Claude in one command
├── tools/                            # Utilities for trimming quickstart assets from the full test set
├── docs/                             # Architecture and pipeline documentation
├── harness_config.toml               # Configuration template (contains no credentials)
├── requirements.txt
├── pyproject.toml
├── CONTRIBUTING.md
├── SECURITY.md
├── LICENSE
├── README.md                         # English README (default)
└── README.zh-CN.md                   # Chinese README
```

## Input Assets

> The repository includes only the test set and minimal scoring assets for the three-task example under `examples/quickstart/`. Production test sets, complete scoring assets, Gold materials, traces, Judge caches, and generated reports are not released with the repository.

### Test-Set Workbook

The test set is an `.xlsx` workbook parsed **by header name**, not by fixed column positions. A batch workbook contains four kinds of sheets:

- an **overview** sheet (task count, mode, task type, budgets and other batch metadata);
- a **shared scoring and gating rules** sheet;
- an optional **technical-indicator** sheet (when it is absent, efficiency-related
  dimensions are downgraded);
- one **task-card** sheet per task, named `Q<number>_<task_id>`.

Sheet names are matched by pattern rather than by exact name, because the task count
embedded in the metadata sheet names changes between rounds. The shipped
[`examples/quickstart/testset/smoke3.xlsx`](examples/quickstart/testset/smoke3.xlsx)
is the canonical reference for the exact layout and header names.

Requirements:

- Each task has a `Q<number>_<task_id>` task-card sheet, and the task ID is the **global primary key**.
- The task text in the task-card sheet must match `query` in the frozen `task.json`.
- The task card should include the task type, Direct/Dynamic mode, delivery requirements, and scoring dimensions.
- Multiple test sets can be passed separated by commas or semicolons and are merged, in order, into one batch.
- For duplicate task IDs, the **first supplied** test set wins; later duplicates are skipped and recorded.

### Scoring Asset Bundle

The scoring assets are a directory containing at least:

```text
<scoring-root>/
├── config/
│   ├── scorecards*.json
│   └── validator-judge-contract*.json
├── runtime/
│   └── smoke12_validator_engine.py
└── assets/
    └── <task_id>/
        └── ...
```

- `config/scorecards*.json`: Scorecards for each task.
- `config/validator-judge-contract*.json`: Contract between the dual judges and the rule engine.
- `runtime/smoke12_validator_engine.py`: Static rule engine used for deterministic validation.
- `assets/<task_id>/`: Scoring materials for each task.

Use `--scoring-root` to explicitly specify the asset-bundle directory. If it is not specified, the system auto-detects a bundle under `[paths] scoring_assets_dir`; when multiple versions of the same family coexist, the one with the highest version number is used.

When `[paths] scoring_assets_dir` is unset, the default root is `scoring_assets/`; the historical Chinese directory name is used only when it is the only one present.

## Configuration

### Precedence

```text
Command-line arguments  >  Environment variables (HARNESS_EVAL_*)  >  Configuration file  >  Built-in defaults
```

Configuration-file search order (only the first existing file is used):

1. The path explicitly specified by `--config` / `HARNESS_EVAL_CONFIG`. **If an explicitly specified path cannot be read, the program exits with an error** rather than silently falling back.
2. `harness_config.toml` in the current working directory.
3. `harness_config.toml` in the repository root.
4. `harness_config.toml` under `HARNESS_EVAL_ROOT`.

### Configuration File

`harness_config.toml` is a configuration template and **contains no real addresses or keys**. It is recommended to copy it to `harness_config.local.toml`, edit the copy, and point to it with `--config ./harness_config.local.toml` or `HARNESS_EVAL_CONFIG`; local configuration is ignored by `.gitignore`.

Main sections:

| Section | Purpose |
| --- | --- |
| `[paths]` | Run root, test set, scoring assets, output directory, and Judge cache directory |
| `[llm]` | Judge gateway address (customizable), streaming switch, timeouts, retries, and output-token limit |
| `[judge]` | Parse retries, whether reasons are mandatory, dual-judge pairing, and model names (customizable) |
| `[runners.*]` | Whether each platform joins the default batch, plus script/path/model overrides |
| `[trace]` | Per-task window, no-progress detection, in-flight silence limit, and repair attempts |
| `[hardgate]` | HardGate caps |
| `[layer2]` | Process-dimension synthesis weights and tool aliases |
| `[dynamic_gold]` | Truncation limits for injecting dynamic-Gold artifacts into the Judge |
| `[pricing]` | Batch-side and evaluation-side unit prices and exchange rates |

Key items:

- `[paths] test_set_xlsx`: Test-set path; defaults to `examples/quickstart/testset/smoke3.xlsx` and supports multiple paths separated by commas or semicolons.
- `[paths] scoring_assets_dir`: Root directory of scoring assets; defaults to `examples/quickstart/scoring-assets`.
- `[llm] base_url`: Base address of the Judge gateway; **empty by default and must be supplied directly or through an environment variable**. The path prefix can be customized for the actual service; the program appends `/chat/completions` automatically.
- `[[judge.models]] candidates`: Judge model names, **customizable**; enter model IDs that the gateway actually accepts and can invoke. J1 and J2 must use different model families.
- API keys are read only from environment variables. **Do not write them into configuration files.**

### Judge LLM Configuration (Required Reading)

Formal evaluation requires a working Judge LLM. If no gateway is configured, or all candidate models fail to respond, a formal batch stops during model probing and reports an error rather than silently producing scores.

**1. The gateway path is customizable**

Set `[llm] base_url` to the base address of a gateway compatible with the OpenAI `chat/completions` protocol. Cloud gateways, internal-network gateways, and local deployments are all supported, and the path prefix can be adjusted for the actual service. The program appends `/chat/completions` automatically and also tries the optional `/models` endpoint:

```toml
[llm]
# Example: https://your-gateway/custom/openai/v1
base_url = 'https://your-gateway/v1'
```

You can also override it with environment variables, which take precedence over the configuration file:

```powershell
$env:HARNESS_EVAL_BASE_URL = "https://your-gateway/v1"
$env:HARNESS_EVAL_API_KEY  = "your-key"
```

```bash
export HARNESS_EVAL_BASE_URL="https://your-gateway/v1"
export HARNESS_EVAL_API_KEY="your-key"
```

The API key is read only from `HARNESS_EVAL_API_KEY` (falling back to `OPENAI_API_KEY`). Do not write it into a configuration file.

> `base_url` should stop before `/chat/completions`; do not append `/chat/completions` yourself.

**2. Model names are customizable**

Edit `candidates` under `[[judge.models]]` and enter model IDs that the gateway actually accepts and can invoke. Each judge can have multiple candidates, which are probed and used as fallbacks in order:

```toml
[[judge.models]]
judge_id = 'J1'
family = 'claude'
candidates = ['claude-opus-5-5']

[[judge.models]]
judge_id = 'J2'
family = 'qwen'
candidates = ['qwen3.8-max']

# Layer 1B blind-comparison judge; likewise use a model ID available on the gateway
[[comparison.models]]
judge_id = 'C1'
family = 'qwen'
candidates = ['qwen3.8-max']
```

Requirements:

- J1 and J2 must come from two different model families (`family` must differ) to avoid same-source judging.
- Names in `candidates` must match the gateway's actual model IDs. If the gateway implements `GET /models`, use it to confirm; case sensitivity is determined by what actually succeeds.
- `[[comparison.models]]` configures the judge used for Layer 1B blind comparison and must also be set.
- By default, `[gold] enabled = false` and `source = 'none'`: Claude is only a platform under evaluation and is not automatically treated as a Gold generator. To use dynamic Gold, specify it explicitly with `--gold-harness`.

**3. Update related settings after changing model names**

`[llm.model_timeouts]`, `[llm.comparison_timeouts]`, and `[pricing.judge.*]` are indexed by model name. After changing a model name, update these keys as well; otherwise the model falls back to global timeouts and fallback prices. Model-specific settings that no longer apply (such as `[llm.model_extra_body.*]`) can be removed.

**4. Run a self-check after configuration**

```powershell
python -m eval_suite selftest
```

The self-check prints the gateway `/models` response (if implemented), J1/J2 probes, and JSON round-trip results. Confirm that every Judge probe succeeds and `healthy = True` before running a formal batch. Without a Judge gateway, you can only use `--mock-judge` to validate the pipeline; those results are not publishable.

### Environment Variables

Judge and framework:

| Variable | Purpose |
| --- | --- |
| `HARNESS_EVAL_BASE_URL` | Judge gateway base address (higher priority than the configuration file) |
| `HARNESS_EVAL_API_KEY` | Judge gateway key (falls back to `OPENAI_API_KEY`) |
| `HARNESS_EVAL_CONFIG` | Configuration-file path |
| `HARNESS_EVAL_TESTSET` | Test-set path (may contain multiple paths) |
| `HARNESS_EVAL_ROOT` | Run/data root directory |
| `HARNESS_EVAL_SCORING_ASSETS` | Scoring-assets root directory |
| `HARNESS_EVAL_SCORING_ENGINE` | Scoring-engine package directory (pin a specific version) |
| `HARNESS_EVAL_REFERENCE_GOLD` | Judge reference-material workbook |
| `HARNESS_EVAL_HEADERS` | Additional HTTP headers for Judge requests |
| `HARNESS_EVAL_MODEL_EXTRA_BODY` | Additional fields for the Judge request body |
| `HARNESS_EVAL_STREAM` | Whether to stream Judge calls |

Platforms and tools (set as needed; none should be committed to version control):

| Variable | Purpose |
| --- | --- |
| `OPENAI_API_KEY` | OpenAI / compatible-gateway key |
| `ANTHROPIC_API_KEY` / `ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_BASE_URL` / `ANTHROPIC_MODEL` | Claude-related access |
| `CLAUDE_BIN` | Path to the Claude Code executable |
| `CODEX_BIN` / `CODEX_HOME` | Codex CLI path and home directory |
| `DSH_BIN` / `DSH_HOME` / `DSH_PERMISSION_MODE` | DSH-related settings |
| `GILDATA_MCP_URL` | External financial-data MCP (needed for Gold re-derivation and similar tasks) |
| `WORKBUDDY_*` | WorkBuddy-related settings (CLI, home, gateway, and so on) |

> If `GILDATA_MCP_URL` is not configured, Gold re-derivation that depends on the external MCP fails explicitly rather than silently degrading.

## Command Line

### Command Overview

| Command | Purpose |
| --- | --- |
| `quickstart` | Run all three examples in one command (tasks 1, 2, 3; Codex + Claude; dynamic Gold disabled) |
| `selftest` | Self-check the gateway and test set |
| `compile` | Compile scoring assets only |
| `batch` | Run the batch only |
| `repair` | Repair unsuccessful cells (requires `--run-dir`) |
| `merge` | Re-merge sharded traces only (requires `--run-dir`) |
| `eval` | Evaluate only (requires existing traces) |
| `admission` | Layer 3A admission gate |
| `process` | Layer 2 process quality |
| `validity` | Layer 3B validity check and release gate |
| `compare` | Layer 1B anonymous blind multi-answer comparison |
| `consistency` | Layer 1C scoring-consistency review |
| `adjudicate` | Generate an adjudication queue (does not change scores) |
| `report` | Generate reports only (requires existing evaluation intermediates) |
| `manual-report` | Read human-correction workbooks and generate manually corrected HTML |
| `tri-report` | Recompute from the P0/P1/P2 perspectives and generate separate HTML reports |
| `all` | End-to-end: batch → compile → evaluate → report |

View help:

```bash
python -m eval_suite --help
python -m eval_suite all --help
```

### Common Options

The following options can be used before or after any subcommand:

| Option | Description |
| --- | --- |
| `--out` | Output root directory (default: `eval_out`) |
| `--config` | Configuration-file path |
| `--testset` | Test-set path; multiple paths can be separated by commas or semicolons |
| `--max-attempts` | Maximum number of dispatches per cell |
| `--timeout-hardgate-level` | Level assigned when a cell still has no answer after all attempts: `P0` or `P1` |
| `--exclude-dimensions` | Dimensions that do not contribute to this batch's score (short name or metric_id) |
| `--run-dir` | Reuse an existing batch directory and skip earlier stages |
| `--batch-id` | Batch ID (generated from a timestamp by default) |
| `--sample` | Select the first N tasks; `0` means all (default) |
| `--select` | Narrow to original task numbers (1-based, comma-separated) |
| `--sample-random` | Then randomly sample N tasks (for smoke tests) |
| `--sample-seed` | Random sampling seed (reproducible) |
| `--harnesses` / `--agents` | Subset of platforms under evaluation, comma-separated |
| `--no-gold` | Do not dispatch a dynamic Gold generator |
| `--gold-source` | Dynamic Gold source: `none` (default, disabled) / `auto` / `dynamic` |
| `--gold-harness` | Platform for dynamic Gold generation; disabled unless specified. Once specified, use it with `--gold-source auto` |
| `--reference-gold` | Judge reference-material workbook (may be repeated) |
| `--no-reference-gold` | Do not inject any reference material |
| `--scoring-root` | Scoring-engine package directory |
| `--correctness-ownership` | `judge_only` (default) / `validator_only` |
| `--mock-judge` | Placeholder Judge; does not call the gateway (results are not publishable) |
| `--allow-degraded-judge` | Continue when a Judge has no available model (results are marked as degraded) |
| `--judge-cache` | Judge cache-file path |
| `--refresh-judge` | Ignore the existing cache and call the gateway again |
| `--json` | Emit `selftest` output as JSON |

Registered platforms: `Codex`, `Claude`, `DSH`, `OpenClaw-Codex`, and `WorkBuddy`. The first four are enabled by default. `WorkBuddy` must be named explicitly with `--agents`, or `[runners.workbuddy] enabled` must be set to `true` in the configuration.

Dynamic Gold is disabled by default, and no agent's answer (including Claude's) is automatically treated as ground truth. To enable it, explicitly pass `--gold-harness <platform> --gold-source auto`; the generator does not enter the ranking.

## Usage

### End-to-End Run

```powershell
# Three built-in examples: tasks 1, 2, 3; Codex + Claude; one command
python -m eval_suite quickstart

# Full pipeline for the first 3 tasks
python -m eval_suite all --testset .\data\testset.xlsx --sample 3

# All tasks
python -m eval_suite all --testset .\data\testset.xlsx

# Reproducible random sample of 3 tasks
python -m eval_suite all --testset .\data\testset.xlsx `
  --sample-random 3 --sample-seed 42

# Specific original task numbers (1-based)
python -m eval_suite all --testset .\data\testset.xlsx --select 1,8,12

# Specify platforms and use a different Gold generator
python -m eval_suite all --testset .\data\testset.xlsx `
  --agents Codex,OpenClaw-Codex --gold-harness Codex --gold-source auto

# Merge multiple test sets into one batch
python -m eval_suite all --testset ".\data\a.xlsx,.\data\b.xlsx"

# Reuse existing traces and regenerate only evaluation and reports
python -m eval_suite all --run-dir .\eval_out\<batch> --skip-batch

# Skip process layers and gates for a quick look at results
python -m eval_suite all --testset .\data\testset.xlsx `
  --sample 3 --skip-layers --skip-compare
```

Default `all` workflow:

1. Freeze the batch inputs (test sets, selection results, and configuration sources).
2. Run the batch synchronously (platforms under evaluation; plus a Gold generator only when dynamic Gold is explicitly enabled).
3. Automatically repair unsatisfactory cells once (disable with `--no-repair`).
4. Compile scoring assets.
5. Run Layer 1A dual-judge evaluation.
6. Run Layer 3A admission.
7. Run Layer 1B blind comparison and Layer 1C consistency review (skip with `--skip-compare`).
8. Run Layer 2 process quality and Layer 3B validity gates (skip with `--skip-layers`).
9. Generate reports.

### Staged Runs

Each step does exactly one thing, which is useful for troubleshooting or partial reruns:

```powershell
# 1) Batch only
python -m eval_suite batch --testset .\data\testset.xlsx

# 2) Evaluate only (existing traces required)
python -m eval_suite eval --run-dir .\eval_out\<batch>

# 3) Process quality / admission gate / validity
python -m eval_suite process   --run-dir .\eval_out\<batch>
python -m eval_suite admission --run-dir .\eval_out\<batch>
python -m eval_suite validity  --run-dir .\eval_out\<batch>

# 4) Blind comparison and consistency
python -m eval_suite compare     --run-dir .\eval_out\<batch>
python -m eval_suite consistency --run-dir .\eval_out\<batch>

# 5) Reports only
python -m eval_suite report --run-dir .\eval_out\<batch>
```

`compile` compiles scoring assets only:

```powershell
python -m eval_suite compile --verbose 3
```

### Batching, Repair, and Merge

Batch execution supports several dispatch controls:

| Option | Description |
| --- | --- |
| `--timeout` | Fixed per-task answer window in seconds (`0` = no wall-clock limit) |
| `--deadline` | Unified deadline in seconds for the same task (`0` = disabled) |
| `--idle-stall` | Number of silent seconds in the event stream before a task is considered to have made no progress |
| `--inflight-stall` | Silence limit when a step has started but not completed |
| `--dsh-approval-stall` | Silence limit for a pending DSH approval |
| `--no-sync` | Fall back to sequential dispatch (synchronous by default) |
| `--dry-run` | Print the dispatch plan without actually dispatching |

Repair:

```powershell
# Repair unsatisfactory cells (by default, failed states and answers without substantive content are included)
python -m eval_suite repair --run-dir .\eval_out\<batch>

# Repair only cells with missing shards
python -m eval_suite repair --run-dir .\eval_out\<batch> --missing-only

# Force re-dispatch of specific task numbers (1-based) with a stated reason
python -m eval_suite repair --run-dir .\eval_out\<batch> `
  --force-questions 3,7 --force-reason "Rerun after criteria change"
```

Repair scope:

- `--repair-scope group` (default): Re-dispatch all platforms for the same task together to keep the task's timing aligned.
- `--repair-scope cell`: Repair only the unsatisfactory platforms. This saves cost, but the repaired answers no longer share the original task timeline.

Merge shards:

```powershell
python -m eval_suite merge --run-dir .\eval_out\<batch>
```

### Evaluation, Comparison, Consistency, and Gates

```powershell
# Layer 1A evaluation
python -m eval_suite eval --run-dir .\eval_out\<batch> --workers 3 --judge-workers 2

# Layer 1B anonymous single-blind comparison
python -m eval_suite compare --run-dir .\eval_out\<batch>

# Layer 1C consistency review (detects anomalies only; does not change scores)
python -m eval_suite consistency --run-dir .\eval_out\<batch>

# Layer 2 process quality
python -m eval_suite process --run-dir .\eval_out\<batch>

# Layer 3A admission
python -m eval_suite admission --run-dir .\eval_out\<batch> --verbose

# Layer 3B validity and release gate
python -m eval_suite validity --run-dir .\eval_out\<batch>
```

- For `eval`, `--workers` controls the number of parallel evaluation runs, and `--judge-workers` controls the number of parallel judges within a single run.
- For `process`, `--cost-comparable` indicates that pricing across the three platforms has been standardized; only then is cost included in efficiency scoring.
- Results from `admission` / `validity` checks are written to `05_evaluation`.
- `--exclude-dimensions` can exclude dimensions from this batch's score, for example `--exclude-dimensions L2_FUNCTIONAL_PATH,L2_RECOVERY`.

### Human Adjudication and Manually Corrected Reports

```powershell
# Generate an adjudication queue (does not change any scores)
python -m eval_suite adjudicate --run-dir .\eval_out\<batch>

# Rebuild the adjudication queue
python -m eval_suite adjudicate --run-dir .\eval_out\<batch> --overwrite

# Read human-correction workbooks and generate manually corrected HTML
python -m eval_suite manual-report --run-dir .\eval_out\<batch> `
  --perspective-one .\corrections\review-one.xlsx `
  --perspective-two .\corrections\review-two.xlsx

# Also write a corrected Excel workbook
python -m eval_suite manual-report --run-dir .\eval_out\<batch> --workbooks

# Three-perspective report
python -m eval_suite tri-report `
  --perspective-one .\corrections\review-one.xlsx `
  --perspective-two .\corrections\review-two.xlsx
```

`manual-report` / `tri-report` read the human-correction sheets and recompute only the output. They **do not modify the original `eval_results.json`**.

### Running a Runner Independently

Each platform can run independently of the orchestrator, which is useful for debugging or collecting a single trace:

```bash
python runners/codex_trace_eval.py --help
python runners/claude_trace_eval.py --help
python runners/dsh_trace_eval.py --help
python runners/openclaw_codex_trace_eval.py --help
python runners/workbuddy_trace_eval.py --help
```

Minimal standalone runner usage (OpenClaw-Codex as an example):

```powershell
python runners/openclaw_codex_trace_eval.py `
  --questions-xlsx .\data\testset.xlsx `
  --only 1,2,3 `
  --out .\eval_out\manual\openclaw_codex_trace.xlsx
```

Notes:

- A runner can run independently or be orchestrated by `batch` / `all`.
- **For comparative evaluation, prefer the orchestrator** to ensure synchronized task dispatch, unified deadlines, and consistent scoring.
- Each platform's authentication is provided through its own environment variables or runner arguments.
- Traces produced directly without the orchestrator must match the column contract expected by the orchestrator before `eval` can reuse them.

## Output Directory and Artifacts

Each batch generates the following under `eval_out/<batch>/`:

```text
eval_out/<batch>/
├── 01_traces/                        # Raw platform traces and batch reports
├── 02_artifacts/                     # Attachments and deliverables archived by platform/task number
├── 03_compiled_assets/               # Scoring packages, process contracts, dynamic Gold
├── 04_runlogs/                       # Normalized runlogs (runlogs.jsonl)
├── 05_evaluation/                    # Evaluation results and gate conclusions for each layer
├── 06_reports/                       # Final reports
└── logs/                             # End-to-end run logs
```

Report file naming convention:

```text
Agent_Harness_Eval_<test-set-label>_<batch>_main_report.html
Agent_Harness_Eval_<test-set-label>_<batch>_three_perspective_report.html
Agent_Harness_Eval_<test-set-label>_<batch>_evaluation_results.xlsx
```

- **Main report**: Self-contained HTML (inline SVG) that opens without external resources.
- **Three-perspective report**: Separate HTML for each of the P0 / P1 / P2 perspectives.
- **Evaluation results**: A single workbook containing P0, P1, and P2.

> All generated directory and file names are ASCII-only. If a test-set label contains non-ASCII characters, it is reduced to an ASCII slug such as `smoke3`, and the batch timestamp keeps files from different runs distinct.

The same preference applies to default inputs: `testset.xlsx` and `scoring_assets/` are looked up first, and the historical Chinese names are kept only as fallbacks so existing deployments continue to work.

## Adding an Agent / Harness Adapter

To add a new platform under evaluation:

1. **Implement a trace-collection script**: Add `runners/<name>_trace_eval.py` under `runners/`, and output a trace workbook and artifact directory according to the column contract used by existing runners.
2. **Register the platform**: Add the platform name and script filename to `RUNNER_FILES` and `REGISTERED_HARNESSES` in `eval_suite/core/config.py`.
3. **Configuration override (optional)**: Add `[runners.<name>]` to `harness_config.toml` to set `enabled`, the script path, the model, and similar options.
4. **Verify**: Run `python runners/<name>_trace_eval.py --help`, then run `selftest` and a one-task `all`.
5. **Integrate scoring**: Confirm that traces produced by the platform can be normalized correctly by `ingest/runlog` and appear as a separate platform column in reports.

`runners/__init__.py` deliberately imports no runner modules. This ensures that every script can run independently and that the `runners/` directory is still discoverable after the package is installed.

## Development, Self-Checks, and Troubleshooting

### Self-Check Commands

```powershell
# Syntax compilation
python -m compileall eval_suite runners run_harness_eval.py

# Entry points and help
python -m eval_suite --help
python -m eval_suite all --help
python run_harness_eval.py --help

# Each runner
Get-ChildItem runners\*_trace_eval.py | ForEach-Object {
  python $_.FullName --help
}
```

### Configuration Self-Check

```powershell
python -c "from eval_suite.core import settings; print(settings.candidates()); print(settings.warnings())"
```

### Package Installation Self-Check

```powershell
python -m pip install --no-deps -e .
invest-agent-eval --help
```

### Troubleshooting

| Symptom | What to Check |
| --- | --- |
| Message says the Judge gateway is empty | Set `HARNESS_EVAL_BASE_URL` or fill in `[llm] base_url` |
| Message says scoring assets cannot be found | Specify the asset bundle with `--scoring-root`, or configure `[paths] scoring_assets_dir` |
| Dynamic Gold fails | Check the Gold generator script and platform credentials; set `GILDATA_MCP_URL` when an external MCP is required |
| Results are not publishable | Check whether `--mock-judge` was used, and whether the Judge was degraded |
| A platform has no score | Check whether it is included in `--agents`, whether it is `enabled`, and whether its trace was produced successfully |
| Task numbers do not match | `--select` uses 1-based original task numbers; when merging multiple test sets, numbering follows the input order |
| Only want to regenerate reports | Use `report --run-dir <batch>`; this does not call the model again |

## Security and Compliance

- The repository contains only the test sets and minimal scoring assets for the three examples under `examples/quickstart/`. Production test sets, complete scoring assets, Gold materials, traces, Judge caches, generated reports, and any credentials are not included.
- `.env`, local configuration, run artifacts, and local data are ignored by `.gitignore`.
- All keys are provided only through environment variables. **Do not write them into configuration files or commit them to version control.**
- Before open-sourcing, confirm that the workspace contains no internal addresses, internal credentials, or personal data.
- If you discover a security issue, report it according to [SECURITY.md](SECURITY.md).

## License

This project is open-sourced under the [Apache License 2.0](LICENSE).

## Contributing

Issues and Pull Requests are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) before submitting, and ensure that new code contains no sensitive data or proprietary assets.
