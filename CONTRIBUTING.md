# Contributing to invest-agent-eval

Thanks for your interest in improving the project. This document covers the
development setup, the non-negotiable data rules, and what a pull request must
contain.

## Ground rules

- **Never commit credentials.** API keys, gateway tokens, session cookies and private endpoints belong in environment variables or a
  local, uncommitted `harness_config.toml`; never in tracked files.
- **Never commit evaluation data.** Test-set workbooks, scoring assets, Gold
  material, traces, judge caches, `eval_out/` trees and generated reports are
  intentionally ignored. Keep proprietary question sets and customer data out
  of the repository.
- **Do not hard-code machine paths.** Use configuration, environment variables
  or relative paths so that the same command works on another machine.
- **Keep the Apache-2.0 license intact.** By contributing you agree that your
  contribution is licensed under the Apache License, Version 2.0.

## Development setup

Requirements: Python 3.11 or newer.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -U pip
python -m pip install -e ".[dev,office,yaml,zstd]"
```

On macOS or Linux the activation command is `source .venv/bin/activate`.

Copy `harness_config.toml` to a local file if you want to experiment, or edit
it in place and keep your changes out of the commit. The checked-in file is a
template with empty gateway and token fields.

## Verification before a pull request

There is no bundled test-suite; verification is done with the built-in self
check plus a few smoke commands:

```powershell
python -m compileall eval_suite runners run_harness_eval.py
python -m eval_suite --help
python -m eval_suite all --help
python -m eval_suite selftest --testset .\data\testset.xlsx
```

If you have a gateway available, run a one-question end-to-end smoke test:

```powershell
python -m eval_suite all --testset .\data\testset.xlsx --sample 1
```

Without a gateway, use the placeholder judge to verify the pipeline wiring:

```powershell
python -m eval_suite all --testset .\data\testset.xlsx --sample 1 --mock-judge
```

## Code style

- Python 4-space indentation, UTF-8, LF line endings (see `.editorconfig`).
- Add type hints where they make an interface clearer.
- Keep configuration in `harness_config.toml` or environment variables; do not
  add new literal gateway URLs, models or filesystem paths to code.
- Comments may be written in Chinese or English. Prefer explaining *why* a
  decision exists over restating what the code does.
- Do not add a CHANGELOG or historical release notes; the README describes the
  current behaviour only.

## Adding an agent or harness adapter

1. Add a runner under `runners/` whose CLI accepts the shared options
   (`--questions-xlsx`, `--out`, `--run-dir`, `--only`, `--timeout`, and so
   on). Look at an existing runner for the exact trace-workbook contract.
2. Register the runner in `eval_suite/core/config.py` (`RUNNER_FILES`,
   `REGISTERED_HARNESSES`, optional `HARNESSES` enablement, model pin and
   configuration overrides).
3. Document the new adapter and its environment variables in `README.md`.
4. Make sure `python runners/<your_runner>.py --help` and the orchestrated
   `--agents <YourName>` path both work.

## Pull request checklist

- [ ] No credentials, private URLs or absolute local paths in the diff.
- [ ] No `.xlsx`, `.html`, `eval_out/`, judge cache or scoring assets added.
- [ ] `python -m compileall eval_suite runners run_harness_eval.py` passes.
- [ ] `python -m eval_suite --help` and the changed subcommand's help pass.
- [ ] README or `docs/` updated when behaviour or configuration changes.
- [ ] The change is covered by a smoke test (real gateway or `--mock-judge`).