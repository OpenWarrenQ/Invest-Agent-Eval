# Security Policy

## Supported versions

This project is at an early stage. Security fixes are applied to the current
`main` line; older snapshots are not maintained separately.

## Reporting a vulnerability

Please do **not** open a public issue for a security problem. Use the private
security advisory feature of the hosting repository (for example, GitHub
"Report a vulnerability") or contact the maintainers through the private
channel listed on the repository page. Include:

- a description of the issue and its impact,
- the affected version or commit,
- reproduction steps or a minimal proof of concept,
- any suggested fix.

We will acknowledge the report and coordinate a disclosure timeline.

## Credentials and configuration

This repository never ships credentials. All secrets are read from the
environment or from a local, uncommitted configuration file:

- judge gateway: `HARNESS_EVAL_BASE_URL`, `HARNESS_EVAL_API_KEY` /
  `OPENAI_API_KEY`;
- WorkBuddy / CodeBuddy: `CODEBUDDY_AUTH_TOKEN`, `CODEBUDDY_API_KEY`,
  `CODEBUDDY_BASE_URL`, and the gateway password variables;
- external MCP: `GILDATA_MCP_URL`.

If a credential is ever committed, revoke and rotate it immediately. Deleting
the file is not sufficient because the value remains in git history.

## Data handling

Test sets, scoring assets, reference answers, traces, judge caches and
generated reports can contain confidential or proprietary information. They
are ignored by `.gitignore` and must stay outside the public repository. Before
publishing logs or screenshots, redact prompts, answers, tool output, tokens
and internal hostnames.

## Scope

Reports about the evaluation methodology, prompt design or scoring logic are
welcome as regular issues. Reports about credential leakage, command injection,
path traversal, unsafe file extraction or unintended network access are
security issues and should follow the private process above.