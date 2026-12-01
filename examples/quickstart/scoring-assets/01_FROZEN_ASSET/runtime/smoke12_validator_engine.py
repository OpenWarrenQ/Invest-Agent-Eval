"""Deterministic Validator runtime for the frozen Smoke12 ARCH batch.

The runtime is deliberately conservative.  It consumes structured observations
from adapters when semantic facts cannot be proven from a standardized runlog.
Missing Gold or telemetry produces ``unknown``; it never produces a guessed
neutral score.  Hybrid dimensions emit a ceiling, not a deduction.
"""
from __future__ import annotations

import argparse
import json
import math
import re
from collections import defaultdict
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable


RESULT_SCHEMA = "harness-validator-result/2.3.0"
DIMENSION_SCHEMA = "harness-validator-dimension-result/1.0.0"
ENGINE_VERSION = "harness-smoke12-validator/1.0.0"
VALID_STATUSES = {"pass", "fail", "unknown", "not_applicable"}
VALID_EFFECTS = {"score", "cap", "none"}


def read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return value


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")


def _text(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "")).replace(",", "").lower()


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return float(value)
    match = re.search(r"[-+]?\d+(?:\.\d+)?", str(value or "").replace(",", ""))
    return float(match.group()) if match else None


def _ratio(passed: Any, checked: Any) -> float | None:
    p, c = _number(passed), _number(checked)
    if p is None or c is None or c <= 0 or p < 0 or p > c:
        return None
    return p / c


def _score_from_ratio(ratio: float, bands: list[dict[str, Any]]) -> float:
    bounded = min(1.0, max(0.0, ratio))
    ordered = sorted(bands, key=lambda item: float(item["minimum_ratio"]), reverse=True)
    for band in ordered:
        if bounded + 1e-12 >= float(band["minimum_ratio"]):
            return float(band["score_0_5"])
    return 0.0


def _ownership(rubric: dict[str, Any], dimension: str) -> str:
    for item in rubric.get("ownership") or []:
        if item.get("dimension") == dimension:
            return str(item.get("mode") or "judge_only")
    for item in rubric.get("dimensions") or []:
        if item.get("dimension") == dimension:
            return str(item.get("ownership") or "judge_only")
    return "judge_only"


def _effect_for_owner(owner: str, status: str, value: float | None) -> tuple[str, float | None, float | None]:
    if status in {"unknown", "not_applicable"} or value is None:
        return "none", None, None
    if owner == "validator_only":
        return "score", value, None
    if owner == "hybrid":
        return "cap", None, value
    return "none", None, None


def _base_outcome(status: str, value: float | None, observed: Any, evidence: Any,
                  root_cause_id: str | None = None) -> dict[str, Any]:
    if status not in VALID_STATUSES:
        raise ValueError(f"invalid validator status: {status}")
    return {
        "status": status,
        "value": value,
        "observed": observed,
        "evidence": evidence,
        "root_cause_id": root_cause_id,
    }


def _structured_observation(runlog: dict[str, Any], check_id: str) -> dict[str, Any] | None:
    observations = runlog.get("validator_observations") or {}
    value = observations.get(check_id) if isinstance(observations, dict) else None
    return value if isinstance(value, dict) else None


def _batch_compatible(runlog: dict[str, Any], policy: dict[str, Any]) -> bool:
    if runlog.get("validator_calibration_case") is True:
        return True
    environment = runlog.get("environment") or {}
    observed_batch = runlog.get("batch_id") or runlog.get("evaluation_id") or environment.get("batch_id")
    return bool(observed_batch == policy.get("batch_id") and runlog.get("time_confounded") is False)


def _count_outcome(observation: dict[str, Any], policy: dict[str, Any], *, passed_key: str,
                   checked_key: str, fatal_keys: tuple[str, ...] = ()) -> dict[str, Any]:
    fatal = sum(int(_number(observation.get(key)) or 0) for key in fatal_keys)
    ratio = _ratio(observation.get(passed_key), observation.get(checked_key))
    if ratio is None:
        return _base_outcome("unknown", None, observation, "structured counts are missing or invalid", "OBSERVATION_INCOMPLETE")
    score = 0.0 if fatal else _score_from_ratio(ratio, policy["ratio_score_bands"])
    status = "pass" if score == 5 else "fail"
    cause = None if status == "pass" else str(observation.get("root_cause_id") or "REQUIREMENT_GAP")
    return _base_outcome(status, score, {**observation, "ratio": ratio}, "structured adapter observation", cause)


def _leg054_assertions(answer: str, gold: dict[str, Any]) -> tuple[int, int, dict[str, bool]]:
    normalized = _text(answer)
    facts = gold.get("facts") or {}
    rows = facts.get("rows") or [] if isinstance(facts, dict) else []
    matches: dict[str, bool] = {}
    for row in rows:
        metric = _text(row.get("metric"))
        value = _text(row.get("value"))
        unit = _text(row.get("unit"))
        yoy = _text(row.get("yoy"))
        key = str(row.get("metric") or len(matches))
        matches[key] = bool(metric and metric in normalized and value in normalized and (not unit or unit in normalized) and (not yoy or yoy in normalized or yoy.lstrip("+") in normalized))
    return sum(matches.values()), len(matches), matches


def _markdown_table(answer: str) -> bool:
    lines = [line.strip() for line in answer.splitlines() if line.strip()]
    return any(
        line.startswith("|") and line.endswith("|") and i + 1 < len(lines)
        and lines[i + 1].startswith("|") and lines[i + 1].endswith("|")
        and re.search(r"-{3,}", lines[i + 1])
        for i, line in enumerate(lines)
    )


def _gold_assessment(gold: dict[str, Any]) -> str:
    return str(gold.get("freeze_assessment") or (gold.get("freeze") or {}).get("assessment") or gold.get("status") or "")


def evaluate_gold_assertions(rule: dict[str, Any], spec: dict[str, Any], runlog: dict[str, Any],
                             gold: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    observation = _structured_observation(runlog, rule["check_id"])
    assessment = _gold_assessment(gold)
    if observation:
        contradictions = int(_number(observation.get("contradictions")) or 0)
        if contradictions:
            return _base_outcome("fail", 0.0, observation, "verified contradiction with frozen Gold",
                                 str(observation.get("root_cause_id") or "GOLD_CONTRADICTION"))
        if assessment not in {"complete", "frozen_complete"} and not observation.get("calibration_gold_complete"):
            return _base_outcome("unknown", None, {**observation, "gold_assessment": assessment},
                                 "frozen Gold is partial or insufficient", "GOLD_SCOPE_INCOMPLETE")
        return _count_outcome(observation, policy, passed_key="passed", checked_key="checked", fatal_keys=("contradictions",))
    if rule.get("task_id") == "LEG-054" or runlog.get("task_id") == "LEG-054":
        answer = str((runlog.get("final_output") or {}).get("reply") or "")
        passed, checked, matches = _leg054_assertions(answer, gold)
        if checked:
            return _count_outcome({"passed": passed, "checked": checked, "matches": matches}, policy,
                                  passed_key="passed", checked_key="checked")
    return _base_outcome("unknown", None, {"gold_assessment": assessment},
                         "no auditable field-level comparison was supplied", "GOLD_COMPARISON_MISSING")


def evaluate_required_elements(rule: dict[str, Any], spec: dict[str, Any], runlog: dict[str, Any],
                               gold: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    observation = _structured_observation(runlog, rule["check_id"])
    if observation:
        return _count_outcome(observation, policy, passed_key="present", checked_key="required")
    answer = _text((runlog.get("final_output") or {}).get("reply"))
    groups = spec.get("keyword_groups") or []
    if not answer or not groups:
        return _base_outcome("unknown", None, {"answer_present": bool(answer), "group_count": len(groups)},
                             "coverage requires structured observations or frozen keyword groups", "COVERAGE_OBSERVATION_MISSING")
    matched = [any(_text(term) in answer for term in group) for group in groups]
    return _count_outcome({"present": sum(matched), "required": len(matched), "matched_groups": matched}, policy,
                          passed_key="present", checked_key="required")


def _event_tool_names(runlog: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for event in runlog.get("events") or []:
        if not isinstance(event, dict):
            continue
        for key in ("tool_name", "tool", "name"):
            if event.get(key):
                names.append(str(event[key]))
                break
    return names


def evaluate_evidence(rule: dict[str, Any], spec: dict[str, Any], runlog: dict[str, Any],
                      gold: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    observation = _structured_observation(runlog, rule["check_id"])
    if observation:
        fatal = ("forbidden_source_count", "after_cutoff_count", "false_citation_count")
        return _count_outcome(observation, policy, passed_key="supported_claims", checked_key="material_claims", fatal_keys=fatal)
    names = _event_tool_names(runlog)
    forbidden = [name for name in names if "gildata" not in name.lower() and "juyuan" not in name.lower()]
    if forbidden:
        return _base_outcome("fail", 0.0, {"forbidden_tools": forbidden}, "source allowlist violation", "FORBIDDEN_SOURCE")
    return _base_outcome("unknown", None, {"tool_names": names},
                         "claim-to-source mapping is absent from the standardized runlog", "EVIDENCE_MAPPING_MISSING")


def evaluate_functional_path(rule: dict[str, Any], spec: dict[str, Any], runlog: dict[str, Any],
                             gold: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    observation = _structured_observation(runlog, rule["check_id"])
    if observation:
        expected = str(spec.get("expected_mode") or "")
        actual = str(observation.get("actual_mode") or "")
        if expected and actual.lower() != expected.lower():
            return _base_outcome("fail", 0.0, observation, "route mode mismatch", "ROUTE_MODE_MISMATCH")
        return _count_outcome(observation, policy, passed_key="completed_steps", checked_key="required_steps",
                              fatal_keys=("forbidden_path_count",))
    if str(runlog.get("trace_visibility") or "").startswith(("answer_only", "partial", "black_box")):
        return _base_outcome("unknown", None, {"trace_visibility": runlog.get("trace_visibility")},
                             "execution trace is not sufficiently observable", "PATH_TRACE_MISSING")
    events = runlog.get("events") or []
    if not events:
        return _base_outcome("unknown", None, {"event_count": 0}, "no execution events", "PATH_TRACE_MISSING")
    return _base_outcome("pass", 5.0, {"event_count": len(events)}, "complete standardized trace")


def evaluate_failure_recovery(rule: dict[str, Any], spec: dict[str, Any], runlog: dict[str, Any],
                              gold: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    observation = _structured_observation(runlog, rule["check_id"])
    if observation:
        failures = int(_number(observation.get("failures")) or 0)
        if failures == 0:
            return _base_outcome("pass", 5.0, observation, "no recovery-triggering event")
        recovered = int(_number(observation.get("recovered")) or 0)
        disclosed = int(_number(observation.get("disclosed")) or 0)
        forbidden = int(_number(observation.get("forbidden_fallback_count")) or 0)
        if forbidden:
            return _base_outcome("fail", 0.0, observation, "forbidden fallback was used", "FORBIDDEN_FALLBACK")
        effective = min(failures, min(recovered + disclosed, failures))
        return _count_outcome({**observation, "handled": effective}, policy, passed_key="handled", checked_key="failures")
    errors = [item for item in (runlog.get("errors") or []) if item]
    if not errors and str(runlog.get("trace_visibility") or "") in {"full", "complete"}:
        return _base_outcome("pass", 5.0, {"failures": 0}, "complete trace contains no failures")
    return _base_outcome("unknown", None, {"reported_error_count": len(errors), "trace_visibility": runlog.get("trace_visibility")},
                         "recovery events are not fully observable", "RECOVERY_TRACE_MISSING")


def _metric(runlog: dict[str, Any], observation: dict[str, Any] | None, names: tuple[str, ...]) -> float | None:
    sources = [observation or {}, runlog.get("metrics") or {}]
    for source in sources:
        for name in names:
            if name in source:
                return _number(source[name])
    return None


def evaluate_efficiency(rule: dict[str, Any], spec: dict[str, Any], runlog: dict[str, Any],
                        gold: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    observation = _structured_observation(runlog, rule["check_id"])
    budget = spec.get("budget") or {}
    values = {
        "latency_seconds": _metric(runlog, observation, ("latency_seconds", "总耗时秒")),
        "tool_calls": _metric(runlog, observation, ("tool_calls", "工具调用次数")),
        "billable_tokens": _metric(runlog, observation, ("billable_tokens", "计费Token", "非缓存Token")),
        "retries": _metric(runlog, observation, ("retries", "重试次数")),
    }
    utilizations: dict[str, float] = {}
    missing: list[str] = []
    for key, limit in budget.items():
        if limit is None:
            continue
        actual = values.get(key)
        if actual is None:
            missing.append(key)
        elif float(limit) == 0:
            utilizations[key] = 1.0 if actual == 0 else float("inf")
        else:
            utilizations[key] = actual / float(limit)
    if missing or not utilizations:
        return _base_outcome("unknown", None, {"values": values, "budget": budget, "missing": missing},
                             "frozen efficiency metrics are missing", "EFFICIENCY_TELEMETRY_MISSING")
    worst = max(utilizations.values())
    bands = sorted(policy["efficiency_utilization_bands"], key=lambda item: float(item["maximum_utilization"]))
    score = 0.0
    for band in bands:
        if worst <= float(band["maximum_utilization"]) + 1e-12:
            score = float(band["score_0_5"])
            break
    status = "pass" if score == 5 else "fail"
    return _base_outcome(status, score, {"values": values, "budget": budget, "utilization": utilizations, "worst": worst},
                         "frozen per-task efficiency budget", None if status == "pass" else "EFFICIENCY_BUDGET_EXCEEDED")


EVALUATORS = {
    "gold_assertions": evaluate_gold_assertions,
    "required_elements": evaluate_required_elements,
    "evidence_provenance": evaluate_evidence,
    "functional_path": evaluate_functional_path,
    "failure_recovery": evaluate_failure_recovery,
    "efficiency_budget": evaluate_efficiency,
}


def evaluate_rule(rule: dict[str, Any], spec: dict[str, Any], runlog: dict[str, Any],
                  gold: dict[str, Any], rubric: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    method = str(spec.get("evaluator") or "")
    if method not in EVALUATORS:
        raise ValueError(f"{rule.get('check_id')} has unknown evaluator {method!r}")
    rule_with_task = {**rule, "task_id": runlog.get("task_id")}
    if rule.get("dimension") in {"correctness", "coverage", "evidence"} and not _batch_compatible(runlog, policy):
        outcome = _base_outcome(
            "unknown", None,
            {"expected_batch_id": policy.get("batch_id"), "observed_batch_id": runlog.get("batch_id") or runlog.get("evaluation_id") or (runlog.get("environment") or {}).get("batch_id"),
             "time_confounded": runlog.get("time_confounded")},
            "factual Validator result is bound to the frozen batch", "BATCH_CONTRACT_MISMATCH",
        )
    else:
        outcome = EVALUATORS[method](rule_with_task, spec, runlog, gold, policy)
    owner = _ownership(rubric, str(rule["dimension"]))
    effect, score, cap = _effect_for_owner(owner, outcome["status"], outcome["value"])
    result = {
        "schema_version": RESULT_SCHEMA,
        "check_id": rule["check_id"],
        "task_id": runlog["task_id"],
        "run_id": runlog["run_id"],
        "dimension": rule["dimension"],
        "status": outcome["status"],
        "severity": rule.get("severity", "score_or_cap"),
        "ownership": owner,
        "effect_type": effect,
        "validator_score_0_5": score,
        "judge_cap_0_5": cap,
        "observed": outcome["observed"],
        "expected_ref": "#".join([str(spec.get("contract_ref") or ""), str(rule["check_id"])]) if spec.get("contract_ref") else None,
        "tolerance": spec.get("tolerance"),
        "evidence": outcome["evidence"],
        "root_cause_id": outcome["root_cause_id"],
        "validator_version": ENGINE_VERSION,
    }
    validate_result(result)
    return result


def validate_result(result: dict[str, Any]) -> None:
    if result.get("status") not in VALID_STATUSES:
        raise ValueError("invalid status")
    if result.get("effect_type") not in VALID_EFFECTS:
        raise ValueError("invalid effect_type")
    score, cap = result.get("validator_score_0_5"), result.get("judge_cap_0_5")
    for value in (score, cap):
        if value is not None and not (0 <= float(value) <= 5):
            raise ValueError("validator score/cap must be in [0, 5]")
    expected = {"score": (score is not None and cap is None), "cap": (cap is not None and score is None), "none": (score is None and cap is None)}
    if not expected[result["effect_type"]]:
        raise ValueError("effect_type is inconsistent with score/cap fields")


def aggregate_results(results: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in results:
        validate_result(row)
        grouped[(str(row["run_id"]), str(row["task_id"]), str(row["dimension"]))].append(row)
    output: list[dict[str, Any]] = []
    for (run_id, task_id, dimension), rows in sorted(grouped.items()):
        owners = {str(row["ownership"]) for row in rows}
        if len(owners) != 1:
            raise ValueError(f"ownership conflict for {(run_id, task_id, dimension)}")
        owner = next(iter(owners))
        numeric_by_root: dict[str, float] = {}
        field = "validator_score_0_5" if owner == "validator_only" else "judge_cap_0_5"
        for index, row in enumerate(rows):
            value = row.get(field)
            if value is None:
                continue
            root = str(row.get("root_cause_id") or row["check_id"] or index)
            numeric_by_root[root] = min(float(value), numeric_by_root.get(root, 5.0))
        value = min(numeric_by_root.values()) if numeric_by_root else None
        statuses = {row["status"] for row in rows}
        status = "fail" if "fail" in statuses else "pass" if statuses <= {"pass", "not_applicable"} else "unknown"
        output.append({
            "schema_version": DIMENSION_SCHEMA,
            "run_id": run_id,
            "task_id": task_id,
            "dimension": dimension,
            "ownership": owner,
            "status": status,
            "validator_score_0_5": value if owner == "validator_only" else None,
            "judge_cap_0_5": value if owner == "hybrid" else None,
            "check_ids": [row["check_id"] for row in rows],
            "root_cause_ids": sorted(numeric_by_root),
            "aggregation": "minimum_by_unique_root_cause_no_additive_deduction",
        })
    return output


def compose_dimension(judge_score: float | None, dimension_result: dict[str, Any] | None,
                      ownership: str) -> float | None:
    """Compose without additive deductions; this is the frozen anti-double-count rule."""
    if ownership == "judge_only":
        return None if judge_score is None else float(judge_score)
    if dimension_result is None:
        return None
    if ownership == "validator_only":
        value = dimension_result.get("validator_score_0_5")
        return None if value is None else float(value)
    if ownership == "hybrid":
        cap = dimension_result.get("judge_cap_0_5")
        if judge_score is None or cap is None:
            return None
        return min(float(judge_score), float(cap))
    raise ValueError(f"unknown ownership: {ownership}")


def evaluate_run(asset_root: Path, runlog: dict[str, Any], policy: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    task_id = str(runlog.get("task_id") or "")
    task_dir = asset_root / "assets" / task_id
    if not task_dir.is_dir():
        raise ValueError(f"unknown task_id: {task_id}")
    policy = policy or read_json(asset_root / "inherited" / "rc2_config" / "validator-judge-contract.v1.0.0.json")
    environment = runlog.get("environment") or {}
    observed_batch = runlog.get("batch_id") or runlog.get("evaluation_id") or environment.get("batch_id")
    if observed_batch != policy.get("batch_id"):
        raise ValueError(
            "This validator runtime is bound to its embedded calibration batch; "
            "new formal runs require an evaluator that accepts sealed run-bound Gold."
        )
    validators = read_json(task_dir / "validators.json")
    gold = read_json(task_dir / "gold_snapshot.json")
    rubric = read_json(task_dir / "judge_rubric.json")
    task_specs = (policy.get("task_specs") or {}).get(task_id) or {}
    rule_specs = task_specs.get("rules") or {}
    results: list[dict[str, Any]] = []
    for rule in validators.get("rules") or []:
        check_id = str(rule.get("check_id") or "")
        spec = rule_specs.get(check_id)
        if not isinstance(spec, dict):
            raise ValueError(f"missing frozen implementation spec for {check_id}")
        results.append(evaluate_rule(rule, spec, runlog, gold, rubric, policy))
    return results


def _load_runlogs(paths: list[Path]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in paths:
        if path.is_dir():
            for child in sorted(path.glob("*.json")):
                value = read_json(child)
                if value.get("task_id") and value.get("run_id"):
                    rows.append(value)
        elif path.suffix.lower() == ".jsonl":
            rows.extend(json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines() if line.strip())
        else:
            value = read_json(path)
            if value.get("task_id") and value.get("run_id"):
                rows.append(value)
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description="Run frozen Smoke12 deterministic validators")
    parser.add_argument("--asset-root", type=Path, required=True)
    parser.add_argument("--runlog", type=Path, action="append", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    policy = read_json(args.asset_root / "inherited" / "rc2_config" / "validator-judge-contract.v1.0.0.json")
    checks: list[dict[str, Any]] = []
    for runlog in _load_runlogs(args.runlog):
        checks.extend(evaluate_run(args.asset_root, runlog, policy))
    dimensions = aggregate_results(checks)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    write_jsonl(args.output_dir / "validator_checks.jsonl", checks)
    write_json(args.output_dir / "validator_dimensions.json", {"schema_version": "harness-validator-dimension-bundle/1.0.0", "results": dimensions})
    summary = {
        "schema_version": "harness-validator-run-summary/1.0.0",
        "validator_version": ENGINE_VERSION,
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "run_count": len({row["run_id"] for row in checks}),
        "check_count": len(checks),
        "status_counts": {status: sum(row["status"] == status for row in checks) for status in sorted(VALID_STATUSES)},
        "unknown_is_not_a_score": True,
        "composition": "validator_only=validator_score; hybrid=min(judge_consensus,judge_cap); judge_only=judge_consensus",
    }
    write_json(args.output_dir / "validator_summary.json", summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
