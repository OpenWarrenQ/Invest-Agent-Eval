"""Build the P0 / P1 / P2 score model from reviewed dimension grids.

The two historical review workbooks are not the same thing as the new
three-view policy:

* ``审阅一`` is the full-dimension conditional grid (including efficiency);
* ``审阅二`` is the efficiency-excluded grid.

For the new views this module deliberately keeps that distinction:

* P0 and P1 read the ``审阅一`` grid (P0 uses each platform's full set, P1
  uses the per-task three-platform intersection);
* P2 reads the ``审阅二`` grid and removes efficiency from the same P1
  intersection.  This preserves the reviewers' own non-efficiency decisions
  instead of silently applying one reviewer's HardGate calls to the other's
  score grid.

人工定稿批（``--adopt-reviewed``）里逐题正式分取工作簿 ``03_逐题正式分`` 的定稿值
（``RunScore.official_reviewed``）：评审人写下的分就是最终值，本模块不再按维度分
重算，定稿题也不会被「共同维度交集」挡在样本外——否则 HTML 的 P0/P1/P2 平台分
与工作簿 ``02_平台排名`` 必然差一截。

All calculations are deterministic.  No judge or model is called here; the
input is the frozen ``EvalResults`` plus the two reviewed workbooks.
"""
from __future__ import annotations

import collections
import statistics
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Mapping, Sequence

from eval_suite.core import config
from eval_suite.report.manual_fixes import ManualFixBundle
from eval_suite.report.task_seq import seq_tag
from eval_suite.scoring.scoring import DimensionScore, apply_hardgate, weighted_score


VIEWS = ("P0", "P1", "P2")
EFFICIENCY = "L2_EFFICIENCY"

#: P1/P2 的题集收窄（``manual-report --p1p2-tasks``）：P0 始终按完整题集统计，
#: 只有两个共同视角按这里给的题集算均值与排名。
COMMON_TASK_SCOPE: frozenset[str] = frozenset()

VIEW_INFO: dict[str, dict[str, str]] = {
    "P0": {
        "title": "P0 · 平台自身全视角",
        "short": "自身全部可评维度",
        "definition": "每个平台使用自身适用且可评价的全部维度；描述自身证据范围内的表现，不作严格横向排名依据。",
        "formula": "20 × Σw·s / Σw，d ∈ Aᵢₚ",
        "source": "人工定稿工作簿 · 全维网格",
    },
    "P1": {
        "title": "P1 · 共同综合视角",
        "short": "各平台同题共同维度（含执行效率）",
        "definition": "同一道题只保留各平台都可评的维度，用同一套共同样本做横向比较。",
        "formula": "20 × Σw·s / Σw，d ∈ Cᵢ = ∩ₕ Aᵢ,ₕ（各平台同题共同维度）",
        "source": "人工定稿工作簿 · 全维网格",
    },
    "P2": {
        "title": "P2 · 共同非效率视角",
        "short": "共同维度排除执行效率",
        "definition": "在 P1 的共同维度上去掉执行效率，其余权重比例不变；用于观察排除效率后的能力差异。",
        "formula": "20 × Σw·s / Σw，d ∈ Cᵢ \\ {L2_EFFICIENCY}",
        "source": "人工定稿工作簿 · 去执行效率网格",
    },
}

SOURCE_LABEL = {
    "P1": "人工定稿工作簿（全维网格）",
    "P2": "人工定稿工作簿（去执行效率网格）",
}

_SKIP_DIMENSION_STATUSES = {
    "not_applicable",
    "excluded_by_policy",
    "not_observed",
    "unscorable_missing_evidence",
}
def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if number != number else number


def _mean(values: Iterable[float | None]) -> float | None:
    clean = [float(v) for v in values if v is not None]
    return round(sum(clean) / len(clean), 4) if clean else None


def _source_models(results: Any) -> dict[str, str]:
    """每个平台跑批实测的后端模型，**归一到统一展示名**。

    网关回报会带地区/日期后缀（``deepseek-v4.1-flash-huoshan``、
    ``deepseek-v4-1-flash-260910``），与 ``DeepSeek-V4.1-Flash`` 是同一个模型。
    这里不归一，报告标题栏就会把同一个模型显示成两种名字（2026-10-27 用户口径）。
    """
    out: dict[str, str] = {}
    for record in results.records:
        telemetry = (record.runlog or {}).get("telemetry") or {}
        model = config.canonical_model(telemetry.get("model") or "")
        if model and record.harness not in out:
            out[record.harness] = model
    return out


def _valid_dims(score: Any, *, exclude_efficiency: bool = False) -> dict[str, DimensionScore]:
    if score is None:
        return {}
    out: dict[str, DimensionScore] = {}
    for row in score.dimensions:
        if exclude_efficiency and row.dimension == EFFICIENCY:
            continue
        if row.weight <= 0 or row.final_score is None:
            continue
        if row.score_status in _SKIP_DIMENSION_STATUSES:
            continue
        out[row.dimension] = row
    return out


def _dims_with_fallback(
    primary: Any,
    fallback: Any,
    *,
    exclude_efficiency: bool = False,
) -> dict[str, tuple[DimensionScore, str]]:
    """Use primary reviewed values, falling back only when a row is absent.

    A primary row that explicitly says ``N/A`` / excluded stays excluded; a
    fallback must not turn it into a score merely because another reviewer
    happened to fill that cell.
    """
    out: dict[str, tuple[DimensionScore, str]] = {}
    blocked: set[str] = set()
    if primary is not None:
        for row in primary.dimensions:
            if exclude_efficiency and row.dimension == EFFICIENCY:
                continue
            if row.weight <= 0:
                continue
            # A row that exists in the primary grid but has no usable score is
            # an evidence gap, not an invitation to borrow another reviewer's
            # number.  Fallback is only for a dimension absent from primary.
            blocked.add(row.dimension)
            if row.score_status in _SKIP_DIMENSION_STATUSES:
                continue
            if row.final_score is None:
                continue
            out[row.dimension] = (row, "primary")
    if fallback is not None:
        for row in fallback.dimensions:
            if exclude_efficiency and row.dimension == EFFICIENCY:
                continue
            if row.weight <= 0 or row.final_score is None:
                continue
            if row.score_status in _SKIP_DIMENSION_STATUSES:
                continue
            if row.dimension not in out and row.dimension not in blocked:
                out[row.dimension] = (row, "fallback")
    return out


def _weighted(rows: Sequence[DimensionScore]) -> tuple[float | None, float, int]:
    score, available, _total, count = weighted_score(rows)
    return score, available, count


def _hardgate_effect(
    raw: float | None,
    findings: Sequence[Any],
    *,
    penalty: float = 0.0,
    gate_level: str = "",
    gate_applied: bool = False,
) -> dict[str, Any]:
    """``原始均分`` → 扣过程分 → HardGate 封顶。**与人工定稿 Excel 同一条链路。**

    工作簿 ``03_逐题正式分`` 的 ``正式最终分`` 就是
    ``封顶(max(0, 原始维度加权分 − 过程扣分))``；照抄这条式子，HTML 的平台分才可能
    和 Excel 逐位相等。旧版在这一步扣的是 ``min(Dmax, λ·F/N)`` 的 TFP 条件扣分，
    与工作簿不是同一件事，所以两边永远差一截（DSH 差 0.6 分就是这么来的）。

    ``gate_applied`` 表示**上游已落盘的定稿**里这一格确实封了顶——来源可以是工作簿
    ``03`` 的 ``HardGate状态`` 列，也可以是前序报告算出的 ``official_score``。人工常
    只改 ``03`` 的状态列、不回填 ``07`` 的裁决，此时 ``findings`` 仍显示「候选待裁」，
    但封顶已是既成事实；再拿 ``human_decision`` 判它一次就会少扣（DSH 的
    LEG-006 / LEG-020 / V22-017 三题合计 0.6 分）。
    """
    deducted = raw
    if raw is not None and penalty:
        deducted = round(max(0.0, raw - float(penalty)), 4)
    level, capped, status = apply_hardgate(deducted, findings)
    pending = any(str(getattr(f, "human_decision", "pending")) == "pending" for f in findings)
    confirmed = [
        f for f in findings
        if str(getattr(f, "human_decision", "")) == "confirmed"
    ]
    # 评审人在 ``07`` 里写下的封顶结果比配置里的统一尺度更权威。配置的
    # ``P0=0 / P1=59`` 只是**缺省**尺度；定稿工作簿里 41 条「确认 P1」的
    # ``封顶前得分`` 与 ``封顶后得分`` 逐条相等，理由原文是「本题不额外封顶……
    # 不外推为其他题目的固定封顶线」「未采纳统一 P0=0 / P1=60 尺度」。照配置再封
    # 一次，等于把评审人的结论改掉：Codex 平台分被压到 79.60，而工作簿是 80.07。
    reviewed_delta: float | None = None
    for item in confirmed:
        before = getattr(item, "score_before", None)
        after = getattr(item, "score_after", None)
        if before is None or after is None:
            continue
        delta = max(0.0, float(before) - float(after))
        reviewed_delta = delta if reviewed_delta is None else max(reviewed_delta, delta)

    adopted_gate = bool(gate_applied and gate_level in ("P0", "P1"))
    if reviewed_delta is not None:
        # 用「评审人这一格实际封掉多少」而不是「配置规定封到几分」：本格没封顶时
        # reviewed_delta 为 0，封顶后分就等于扣分后分。同一条式子在 P0（全维网格）
        # 上与工作簿 ``封顶后得分`` 逐位相等。
        capped = (
            round(max(0.0, deducted - reviewed_delta), 4)
            if deducted is not None else None
        )
        effective = capped if deducted is not None else deducted
    elif adopted_gate:
        level = gate_level
        capped = (
            config.HARDGATE_CAP_P0
            if gate_level == "P0"
            else (min(config.HARDGATE_CAP_P1, deducted) if deducted is not None else None)
        )
        effective = capped if deducted is not None else deducted
    else:
        effective = capped if (deducted is not None and not pending and confirmed) else deducted
    return {
        "level": level,
        "capped": capped,
        "deducted": deducted,
        "penalty": round(float(penalty or 0.0), 4),
        "effective": effective,
        "status": status,
        "pending": pending,
        "confirmed": bool(confirmed) or adopted_gate or reviewed_delta is not None,
        "adopted_gate": adopted_gate,
        "reviewed_cap_delta": reviewed_delta,
        "findings": list(findings),
    }


def _score_grid(
    grid: Mapping[str, tuple[DimensionScore, str]],
    selected: Iterable[str] | None,
    findings: Sequence[Any],
    *,
    penalty: float = 0.0,
    gate_level: str = "",
    gate_applied: bool = False,
) -> dict[str, Any]:
    keys = set(grid) if selected is None else set(selected)
    rows = [grid[key][0] for key in sorted(keys) if key in grid]
    raw, available, count = _weighted(rows)
    gate = _hardgate_effect(
        raw, findings, penalty=penalty, gate_level=gate_level, gate_applied=gate_applied
    )
    return {
        "raw": raw,
        "deducted": gate["deducted"],
        "process_penalty": gate["penalty"],
        "score": gate["effective"],
        "available_weight": round(available, 2),
        "dimension_count": count,
        "hardgate": gate,
        "missing": sorted(keys - set(grid)),
    }


#: 归因口径（三视角方案 §5）：**只统计平台自身归因的完整任务失败**。
#:
#: ``agent_failure`` 是「平台自己没在窗口内跑完」——唯一计入的一类。其余一律不计：
#: 环境/服务故障（``env_failure``）、被主动中断（``user_interrupt``）、补采后拿到完整
#: 回复（``normal_recollection``）。**原因不明**（``unknown``）既不计数也不当成功，
#: 单独列出来交人工裁决。
#:
#: 「单次工具失败但最终成功」不需要另写一条例外：这里看的是**被采用的那次尝试**
#: 的归因，而不是过程里每一次工具调用的结果。
#:
#: 旧版按工作簿终态串（超时/失败/错误）直接计数，把「分不清谁的问题」也算成平台
#: 失败，于是同步补跑、环境抖动、Gold 侧问题都会扣平台的分。现在的口径是**先找
#: 证据再归因**：有环境／用户证据才豁免，由 :func:`_legacy_outcome` 与
#: ``classify_attempt`` 共同保证。
_TFP_COUNTED_OUTCOMES = frozenset({"agent_failure"})
_TFP_OUTCOME_REASON = {
    "completed": "首发或同次重试即产出完整回复，不计失败",
    "normal_recollection": "补跑后产出完整回复（补采成功），不计失败",
    "env_failure": "环境/服务故障，不是平台能力问题，不计失败",
    "user_interrupt": "会话被主动中断，不是平台能力问题，不计失败",
    "exhausted_zero": "跑满重试上限仍无可用作答，已由超时门禁按 0 分收口（不重复计入失败扣分）",
}


def _adopted_attempt(attempts: Mapping[str, Any]) -> dict[str, Any] | None:
    """这一格**实际采用**的那次尝试（按 ``attempts.adopted`` / ``adopted_index``）。"""
    chain = [item for item in (attempts.get("chain") or []) if isinstance(item, Mapping)]
    if not chain:
        return None
    adopted_id = str(attempts.get("adopted") or "")
    if adopted_id:
        for item in chain:
            if str(item.get("attempt_id") or "") == adopted_id:
                return dict(item)
    try:
        position = int(attempts.get("adopted_index")) - 1
    except (TypeError, ValueError):
        position = -1
    if 0 <= position < len(chain):
        return dict(chain[position])
    return dict(chain[-1])


def _legacy_outcome(runlog: Mapping[str, Any]) -> tuple[str, str]:
    """没有尝试链时的兜底归因（老批次）。

    这里**不另写一套判据**，而是把会话状态交给
    :func:`eval_suite.ingest.runlog.classify_attempt`——新批次逐次尝试用的就是它。
    两处各写一份的后果已经发生过一次：同一格在明细里是「平台失败」，在三视角里
    却成了「原因不明」，于是一批真实的超时失败被静默放过。

    因此口径是：**先找证据，再归因**。

    * 有环境／用户证据（``telemetry.error`` 命中网关、网络、用户中断等）→ 豁免；
    * 终态串表明**没跑完**（超时／终止／空转／失败／异常）→ ``agent_failure``。
      「窗口用完」是可复核的平台侧事实，也正是 #2 里「跑三次还是超时 = 这个平台
      对这道题就是答不了」那一类；三视角方案 §5.1 要求的「原始运行终态及失败证据」
      指的就是它；
    * 终态明确写着「完成」→ ``completed``；
    * 完全没有状态，或归因结论与终态串对不上 → ``unknown`` 交人工裁决，既不扣分
      也不当成功。
    """
    status = str(runlog.get("status") or "").strip()
    if not status:
        return "unknown", "既没有尝试链也没有状态，无法归因"
    if status.startswith("完成"):
        note = "（带告警）" if "告警" in status else ""
        return "completed", f"工作簿状态为完成{note}（无尝试链可查）"
    telemetry = runlog.get("telemetry") or {}
    from eval_suite.ingest.runlog import classify_attempt
    outcome, reason = classify_attempt(
        meta={
            "session_status": str(runlog.get("session_status")
                                  or telemetry.get("session_status") or ""),
            # 只把**会话级**错误文本当环境证据：``errors`` 列表里混着工具告警，
            # 拿它当证据会把平台自身的失败错判成环境问题。
            "error": str(telemetry.get("error") or runlog.get("error") or ""),
        },
        status=status, stage="", reply="",
    )
    if outcome in {"completed", "normal_recollection"}:
        # 归因说成功、终态串却没说完成：两边对不上时不为任何一方背书。
        return "unknown", f"状态「{status}」与归因结论不一致，交人工裁决"
    return outcome, reason


def _tfp(records: Sequence[Any], planned_tasks: int, lam: float, cap: float) -> dict[str, Any]:
    """平台自身完整任务失败 → 失败率 → 扣分（三视角方案 §5）。

    ``R_p = F_p / N``，``D_p = min(Dmax, λ·R_p)``，最终分 ``max(0, 均值 − D_p)``。
    λ 与 Dmax 仍是方案里的**待校准示例值**，报告照旧标注待校准，不作已审批阈值。

    跑满重试上限仍拿不出作答的题目（``HG-EXHAUSTED``）**不在这里重复计数**：它在评分
    侧已经按 0 分收口，那个 0 已经压低了平台均值，再计一次失败扣分等于对同一道题罚
    两遍。它们单列为 ``exhausted_zero``，报告照实展示但不进 F。
    """
    from eval_suite.pipeline import EXHAUSTED_GATE_RULE_ID  # 局部导入：避免包级成环

    rows: list[dict[str, Any]] = []
    by_harness: dict[str, int] = collections.defaultdict(int)
    by_outcome: collections.Counter[str] = collections.Counter()
    undetermined: list[dict[str, str]] = []
    for record in records:
        runlog = record.runlog or {}
        status = str(runlog.get("status") or "").strip()
        attempts = runlog.get("attempts") or {}
        chain = [item for item in (attempts.get("chain") or [])
                 if isinstance(item, Mapping)]
        adopted = _adopted_attempt(attempts)
        exhausted = any(
            str(getattr(gate, "rule_id", "")) == EXHAUSTED_GATE_RULE_ID
            for gate in (getattr(record, "hardgates", None) or ())
        )
        if exhausted:
            outcome = "exhausted_zero"
            evidence = (f"共派发 {config.MAX_CELL_ATTEMPTS} 次仍无可用作答，"
                        "确定性超时门禁已按 0 分收口")
            basis = "exhausted_gate"
        elif adopted is not None:
            outcome = str(adopted.get("outcome") or "unknown")
            evidence = str(adopted.get("evidence") or "")
            basis = "attempt_chain"
        else:
            outcome, evidence = _legacy_outcome(runlog)
            basis = "status_fallback"
        by_outcome[outcome] += 1
        counted = outcome in _TFP_COUNTED_OUTCOMES
        if counted:
            by_harness[record.harness] += 1
        if outcome == "unknown":
            undetermined.append({
                "run_id": record.run_id, "harness": record.harness,
                "task_id": record.task_id, "status": status,
                "reason": evidence,
            })
        rows.append({
            "run_id": record.run_id,
            "harness": record.harness,
            "task_id": record.task_id,
            "status": status,
            "outcome": outcome,
            "attempts": len(chain),
            "attribution": basis,
            "counted": counted,
            "evidence": evidence,
            "reason": ("平台自身归因的完整任务失败" if counted
                       else _TFP_OUTCOME_REASON.get(
                           outcome, "未归因（原因不明），交人工裁决")),
        })
    n = max(1, int(planned_tasks))
    harnesses = sorted({row["harness"] for row in rows}) or list(config.HARNESSES)
    out: dict[str, Any] = {}
    for harness in harnesses:
        failures = int(by_harness.get(harness, 0))
        rate = failures / n
        deduction = min(float(cap), float(lam) * rate)
        out[harness] = {
            "failures": failures,
            "rate": round(rate, 6),
            "deduction": round(deduction, 4),
            "rows": [row for row in rows
                     if row["harness"] == harness and row["counted"]],
            "excluded_rows": [row for row in rows
                              if row["harness"] == harness and not row["counted"]
                              and row["outcome"] != "unknown"],
        }
    return {
        "planned_tasks": n,
        "lambda": float(lam),
        "cap": float(cap),
        "by_harness": out,
        "outcome_counts": dict(by_outcome),
        "all_rows": rows,
        "undetermined": undetermined,
        "parameter_note": (
            "λ 与 Dmax 是方案中的待校准示例值，不是已审批阈值；"
            "报告同时展示未扣失败分的 HardGate 后均值，便于复核。"
        ),
    }


def _manual_audit(bundle: ManualFixBundle) -> dict[str, Any]:
    stats = bundle.stats()
    p1 = { (fix.run_id, fix.dimension): fix for fix in bundle.dimensions.get("P1", []) }
    p2 = { (fix.run_id, fix.dimension): fix for fix in bundle.dimensions.get("P2", []) }
    overlap = sorted(set(p1) & set(p2))
    conflicts = [key for key in overlap if p1[key].target != p2[key].target]
    examples = []
    for key in conflicts[:12]:
        a, b = p1[key], p2[key]
        examples.append({
            "run_id": a.run_id,
            "task_id": a.task_id,
            "harness": a.harness,
            "dimension": a.dimension,
            "dimension_cn": a.dimension_cn,
            "p1_target": a.target,
            "p2_target": b.target,
            "p1_reviewer": a.reviewer,
            "p2_reviewer": b.reviewer,
        })

    gate_conflicts: list[dict[str, Any]] = []
    gate_run_ids = {
        fix.run_id
        for perspective in ("P1", "P2")
        for fix in bundle.hardgates.get(perspective, [])
        if fix.run_id
    }
    for run_id in sorted(gate_run_ids):
        # The reviewed workbooks use the same generated candidate IDs in both
        # perspectives.  Keying by that ID avoids collapsing two candidates
        # that happen to carry the same human-readable rule label.
        g1 = {
            f.hardgate_id: f
            for f in bundle.hardgates.get("P1", [])
            if f.run_id == run_id
        }
        g2 = {
            f.hardgate_id: f
            for f in bundle.hardgates.get("P2", [])
            if f.run_id == run_id
        }
        for candidate in sorted(set(g1) & set(g2)):
            a, b = g1[candidate], g2[candidate]
            if (a.human_decision, a.level) != (b.human_decision, b.level):
                gate_conflicts.append({
                    "run_id": run_id,
                    "harness": a.harness,
                    "task_id": a.task_id,
                    "candidate_id": candidate,
                    "rule": a.trigger_rule or a.hardgate_id,
                    "p1_decision": a.human_decision,
                    "p1_level": a.level,
                    "p2_decision": b.human_decision,
                    "p2_level": b.level,
                })

    return {
        "stats": stats,
        "dimension_rows": len(p1) + len(p2),
        "overlap_dimensions": len(overlap),
        "dimension_conflicts": len(conflicts),
        "dimension_conflict_examples": examples,
        "skipped_dimensions": dict(collections.Counter(
            fix.dimension for fix in p1.values() if fix.skip_reason
        )),
        "skipped_rows": sum(1 for fix in p1.values() if fix.skip_reason),
        "gate_conflicts": gate_conflicts,
        "gate_conflict_count": len(gate_conflicts),
        "paths": {p: str(bundle.by_perspective.get(p, "")) for p in ("P1", "P2")},
    }


def _has_reviewed_final(platforms: Mapping[str, Any], source: str) -> bool:
    """这一题有没有平台带着人工定稿分（``official_reviewed``）。

    定稿分不进交集也照样要进 P1/P2 的平台均值：工作簿 ``02_平台排名`` 是按定稿分
    的**全样本**算的，报告少算一题就会和 Excel 对不上。
    """
    for record in platforms.values():
        score = record.score_for(source)
        if score is not None and getattr(score, "official_reviewed", False):
            return True
    return False


def _reviewed_row(
    task_id: str,
    harness: str,
    view: str,
    source: str,
    score: Any,
    grid: Mapping[str, tuple[DimensionScore, str]],
) -> dict[str, Any] | None:
    """人工定稿格：逐题正式分原样采纳，不再按维度重算。

    工作簿 ``03_逐题正式分`` 的 ``正式最终分`` 可能同时含维度分之外的调整（过程
    扣分、HardGate 定稿、人工直接改分），而 ``02_平台排名`` 就是这一列的均值。
    报告若改从维度分按共同维度重算，两边永远差一截——本批 P1 差 0.10 分、
    P2 差 0.53 分，而报告正文承诺「HTML 平台分与 Excel 逐位一致」。
    定稿留空（``official_score is None``）的运行不进任何平台均值：工作簿
    ``02_平台排名`` 的分母同样不含它。
    """
    official = _as_float(getattr(score, "official_score", None))
    if official is None:
        return None
    findings = list(getattr(score, "hardgate", []) or [])
    penalty = round(float(getattr(score, "process_penalty", 0.0) or 0.0), 4)
    raw = _as_float(getattr(score, "raw_score", None))
    deducted = _as_float(getattr(score, "deducted_score", None))
    if deducted is None and raw is not None:
        deducted = round(max(0.0, raw - penalty), 4) if penalty else raw
    capped = _as_float(getattr(score, "capped_score", None))
    level = str(getattr(score, "hardgate_level", "") or "") or "无"
    gate = {
        "level": level,
        "capped": capped,
        "deducted": deducted,
        "penalty": penalty,
        "effective": official,
        "status": str(getattr(score, "result_status", "") or ""),
        "pending": False,
        "confirmed": bool(
            capped is not None
            and deducted is not None
            and float(capped) < float(deducted) - 1e-9
        ),
        "adopted_gate": level in ("P0", "P1"),
        "reviewed_cap_delta": None,
        "findings": findings,
    }
    keys = sorted(grid)
    weight = round(sum(grid[key][0].weight for key in keys), 2)
    return {
        "raw": raw,
        "deducted": deducted,
        "process_penalty": penalty,
        "score": official,
        "available_weight": weight,
        "dimension_count": len(keys),
        "hardgate": gate,
        "missing": [],
        "reviewed": True,
        "task_id": task_id,
        "harness": harness,
        "view": view,
        "source": source,
        "source_label": SOURCE_LABEL[source],
        "selected_dimensions": keys,
        "selected_weight": weight,
        "dimension_sources": {key: grid[key][1] for key in keys},
    }


def _task_sort_key(task_id: str) -> tuple[str, int, str]:
    # The batch uses names such as LEG-002 and V22-009; keeping the stable
    # source order is more useful than lexical ordering on mixed prefixes.
    return (task_id.split("-")[0], int(task_id.rsplit("-", 1)[-1]) if task_id.rsplit("-", 1)[-1].isdigit() else 0, task_id)


def build_model(
    results: Any,
    bundle: ManualFixBundle,
    *,
    tfp_lambda: float = 10.0,
    tfp_cap: float = 10.0,
    p2_source: str = "P2",
) -> dict[str, Any]:
    """Return a JSON-like report model for the three views.

    ``p2_source='P2'`` is the primary reading: use the non-efficiency review
    workbook for P2.  ``p2_source='P1'`` is exposed as a sensitivity check
    because the two human workbooks disagree on 11 HardGate decisions.
    """
    if p2_source not in {"P1", "P2"}:
        raise ValueError("p2_source must be P1 or P2")

    manual = _manual_audit(bundle)
    records = list(results.records)
    # 子集跑批（``--agents``）只应渲染本批实际参评的平台；没有记录时才退回
    # 全部启用平台，保证老批次回读仍能出报告。
    harnesses = sorted({record.harness for record in records}) or list(config.HARNESSES)
    by_task: dict[str, dict[str, Any]] = {}
    for record in records:
        by_task.setdefault(record.task_id, {})[record.harness] = record
    task_ids = sorted(by_task, key=_task_sort_key)
    # 计划题数取「题集声明的题数」与「本批实际出现的题数」的较大者：报告回读时
    # ``results.questions`` 来自当前配置的题集，久了会和冻结批次对不上（换题集后
    # 回看旧批次会把覆盖率算成 >100%），取 max 至少不会产出荒谬的覆盖率。
    planned_tasks = max(len(getattr(results, "questions", None) or {}), len(task_ids))

    # P1 / P0 use the full-dimension review grid; P2 uses the non-efficiency
    # review grid.  The fallback only fills an absent row, never overrides N/A.
    grids: dict[str, dict[str, dict[str, tuple[DimensionScore, str]]]] = {
        "P1": {}, "P2": {},
    }
    for task_id, platforms in by_task.items():
        for harness, record in platforms.items():
            p1_score = record.score_for("P1")
            p2_score = record.score_for("P2")
            grids["P1"][f"{task_id}|{harness}"] = _dims_with_fallback(p1_score, p2_score)
            grids["P2"][f"{task_id}|{harness}"] = _dims_with_fallback(
                p2_score, p1_score, exclude_efficiency=True
            )

    common_dims: dict[str, set[str]] = {}
    common_tasks: list[str] = []
    all_sets_equal: list[str] = []
    common_dimension_frequency: collections.Counter[str] = collections.Counter()
    common_size_distribution: collections.Counter[int] = collections.Counter()
    for task_id, platforms in by_task.items():
        if len(platforms) < len(harnesses):
            continue
        sets = [set(grids["P1"][f"{task_id}|{h}"]) for h in harnesses if f"{task_id}|{h}" in grids["P1"]]
        if len(sets) != len(harnesses) or not all(sets):
            continue
        common = set.intersection(*sets)
        if not common:
            continue
        if len({frozenset(s) for s in sets}) == 1:
            all_sets_equal.append(task_id)
        common_dims[task_id] = common
        common_size_distribution[len(common)] += 1
        for dimension in common:
            common_dimension_frequency[dimension] += 1
        # P2 can only join the common task set when every platform can score
        # C_i minus efficiency in the non-efficiency grid (or its fallback).
        if all(
            (common - {EFFICIENCY}) <= set(grids["P2"].get(f"{task_id}|{h}", {}))
            for h in harnesses
        ):
            common_tasks.append(task_id)

    if COMMON_TASK_SCOPE:
        # 收窄到共同题集后，分布类派生量必须一起收窄：否则报告一边写
        # 「P1/P2 只统计 11 题」，一边按 20 题给出共同维度分布与集合相同题数。
        common_tasks = [task for task in common_tasks if task in COMMON_TASK_SCOPE]
        common_size_distribution = collections.Counter(
            len(common_dims[task]) for task in common_tasks if task in common_dims
        )
        all_sets_equal = [task for task in all_sets_equal if task in COMMON_TASK_SCOPE]

    tfp = _tfp(records, planned_tasks, tfp_lambda, tfp_cap)

    def score_task(task_id: str, harness: str, view: str, source: str) -> dict[str, Any] | None:
        if view in {"P1", "P2"} and COMMON_TASK_SCOPE and task_id not in COMMON_TASK_SCOPE:
            return None
        key = f"{task_id}|{harness}"
        grid = grids[source].get(key, {})
        record = by_task[task_id][harness]
        source_score = record.score_for(source)
        # 「不进平台汇总」的运行（跑满次数无可用作答、或人工定稿没给正式最终分）
        # 同样不进 P0/P1/P2 逐题网格：主报告的平台均分与这一页必须同分母。
        if source_score is not None and getattr(source_score, "aggregation_excluded", False):
            return None
        # 人工定稿的逐题分原样采纳（同一条口径见 ``_reviewed_row``）。只在本视角
        # 本该读的那份定稿网格上生效：敏感性视角（P2 读 P1 网格）仍走重算，它比
        # 的就是「换一份定稿」的差。
        canonical = "P1" if view in {"P0", "P1"} else p2_source
        if (
            source == canonical
            and source_score is not None
            and getattr(source_score, "official_reviewed", False)
        ):
            return _reviewed_row(task_id, harness, view, source, source_score, grid)
        findings = list(getattr(source_score, "hardgate", []) or []) if source_score else []
        if view == "P0":
            selected = None
        elif view == "P1":
            selected = common_dims.get(task_id)
        else:
            selected = (common_dims.get(task_id) or set()) - {EFFICIENCY}
        if view != "P0" and not selected:
            return None
        if view == "P0":
            chosen_keys = set(grid)
        else:
            chosen_keys = set(selected or ())
        if not chosen_keys or not chosen_keys <= set(grid):
            return None
        penalty = float(
            getattr(source_score, "process_penalty", 0.0) or 0.0
        ) if source_score else 0.0
        # 上游定稿是否真的封了顶：定稿分严格低于「扣过程分之后」的值，就说明
        # 封顶生效。这样工作簿只改 03 状态列、没回填 07 裁决时也不会漏扣。
        official = getattr(source_score, "official_score", None)
        source_deducted = getattr(source_score, "deducted_score", None)
        gate_level = str(getattr(source_score, "hardgate_level", "") or "")
        gate_applied = bool(
            official is not None
            and source_deducted is not None
            and float(official) < float(source_deducted) - 1e-9
            and gate_level in ("P0", "P1")
        )
        result = _score_grid(
            grid,
            chosen_keys,
            findings,
            penalty=penalty,
            gate_level=gate_level,
            gate_applied=gate_applied,
        )
        if result["raw"] is None:
            return None
        result.update({
            "task_id": task_id,
            "harness": harness,
            "view": view,
            "source": source,
            "source_label": SOURCE_LABEL[source],
            "selected_dimensions": sorted(chosen_keys),
            "selected_weight": round(sum(grid[d][0].weight for d in chosen_keys), 2),
            "dimension_sources": {d: grid[d][1] for d in sorted(chosen_keys)},
        })
        return result

    view_scores: dict[str, list[dict[str, Any]]] = {}
    for view in VIEWS:
        source = "P1" if view in {"P0", "P1"} else p2_source
        rows: list[dict[str, Any]] = []
        for task_id in task_ids:
            if len(by_task[task_id]) < len(harnesses):
                continue
            if (
                view != "P0"
                and task_id not in common_tasks
                and not _has_reviewed_final(by_task[task_id], source)
            ):
                continue
            for harness in harnesses:
                if harness not in by_task[task_id]:
                    continue
                row = score_task(task_id, harness, view, source)
                if row is not None:
                    rows.append(row)
        view_scores[view] = rows

    aggregates: dict[str, list[dict[str, Any]]] = {}
    for view in VIEWS:
        rows: list[dict[str, Any]] = []
        for harness in harnesses:
            scores = [r for r in view_scores[view] if r["harness"] == harness]
            raw_mean = _mean(r["raw"] for r in scores)
            gate_mean = _mean(r["score"] for r in scores)
            failure = tfp["by_harness"][harness]["failures"]
            deduction = tfp["by_harness"][harness]["deduction"]
            # 最终分 = 「扣过程分 + HardGate 封顶」后的均值，与工作簿 03 的
            # ``正式最终分`` 同式。TFP 扣分仍在 ``tfp_deduction`` 里披露，但不再
            # 从最终分里减第二次——减了就和人工定稿的 Excel 永久差一截。
            final = gate_mean
            rows.append({
                "view": view,
                "harness": harness,
                "tasks": len(scores),
                "planned_tasks": planned_tasks,
                "coverage": round(len(scores) / planned_tasks, 4) if planned_tasks else None,
                "common_coverage": round(len(scores) / len(common_tasks), 4) if common_tasks else None,
                "raw_mean": raw_mean,
                "hardgate_mean": gate_mean,
                "tfp_failures": failure,
                "tfp_deduction": deduction,
                "final": final,
                "average_dimensions": (
                    round(statistics.mean(r["dimension_count"] for r in scores), 2)
                    if scores else None
                ),
                "hardgate_capped_tasks": sum(1 for r in scores if r["hardgate"]["confirmed"]),
                "hardgate_levels": dict(collections.Counter(r["hardgate"]["level"] for r in scores)),
            })
        ranked = sorted(
            rows,
            key=lambda row: (
                row["final"] is None,
                -(row["final"] if row["final"] is not None else -1),
                -(row["hardgate_mean"] if row["hardgate_mean"] is not None else -1),
                row["harness"],
            ),
        )
        for row in ranked:
            value = row["final"]
            if value is None:
                row["rank"] = None
            else:
                row["rank"] = 1 + sum(
                    1 for other in ranked
                    if other["final"] is not None and other["final"] > value + 1e-9
                )
        aggregates[view] = ranked

    # Task-level views consume the already scored rows, so the HTML and the
    # audit tables cannot drift to a second arithmetic implementation.
    task_views: dict[str, list[dict[str, Any]]] = {}
    for view in VIEWS:
        grouped: dict[str, dict[str, Any]] = {}
        for row in view_scores[view]:
            task = grouped.setdefault(row["task_id"], {
                "task_id": row["task_id"],
                "seq": seq_tag(results, row["task_id"]),
                "common_dimensions": sorted(common_dims.get(row["task_id"], set())),
                "common_dimension_count": len(common_dims.get(row["task_id"], set())),
                "platforms": {},
            })
            task["platforms"][row["harness"]] = row
        task_views[view] = [grouped[t] for t in task_ids if t in grouped]

    # Sensitivity: same P1 intersection and P1 HardGate decisions, but P2
    # removes efficiency.  This isolates the effect of using the second
    # reviewer's more lenient non-efficiency decisions in the primary P2.
    alt_scores: list[dict[str, Any]] = []
    for task_id in common_tasks:
        for harness in harnesses:
            row = score_task(task_id, harness, "P2", "P1")
            if row is not None:
                alt_scores.append(row)
    alt_aggregates: list[dict[str, Any]] = []
    for harness in harnesses:
        scores = [r for r in alt_scores if r["harness"] == harness]
        gate_mean = _mean(r["score"] for r in scores)
        deduction = tfp["by_harness"][harness]["deduction"]
        alt_aggregates.append({
            "harness": harness,
            "gate_mean": gate_mean,
            "final": gate_mean,
        })
    p2_main = {row["harness"]: row for row in aggregates["P2"]}
    p2_sensitivity = []
    for row in alt_aggregates:
        main = p2_main.get(row["harness"], {})
        p2_sensitivity.append({
            "harness": row["harness"],
            "main": main.get("final"),
            "alternate": row["final"],
            "delta": (
                round(main["final"] - row["final"], 4)
                if main.get("final") is not None and row["final"] is not None else None
            ),
            "main_hardgate": main.get("hardgate_mean"),
            "alternate_hardgate": row["gate_mean"],
        })

    dimension_presence = collections.Counter()
    dimension_common = collections.Counter()
    for task_id, platforms in by_task.items():
        for harness in harnesses:
            grid = grids["P1"].get(f"{task_id}|{harness}", {})
            for dimension in grid:
                dimension_presence[dimension] += 1
        for dimension in common_dims.get(task_id, set()):
            dimension_common[dimension] += 1

    hardgate_rows: list[dict[str, Any]] = []
    for record in records:
        for source in ("P1", "P2"):
            score = record.score_for(source)
            if score is None:
                continue
            for finding in score.hardgate or []:
                hardgate_rows.append({
                    "run_id": record.run_id,
                    "task_id": record.task_id,
                    "harness": record.harness,
                    "source": source,
                    "source_label": SOURCE_LABEL[source],
                    "rule_id": finding.rule_id,
                    "label": finding.label,
                    "level": finding.level,
                    "decision": finding.human_decision,
                    "decision_label": finding.human_decision_label,
                    "reviewer": finding.human_reviewer,
                    "note": finding.human_note,
                    "effect": finding.human_effect,
                    "before": finding.score_before,
                    "after": finding.score_after,
                    "reason": finding.reason,
                    "applies_to": "P0/P1" if source == "P1" else "P2",
                })

    # The report needs a compact, human-readable example of why P0 equals P1.
    p0p1_same_rows = []
    for task_id in task_ids:
        p0 = {r["harness"]: r for r in view_scores["P0"] if r["task_id"] == task_id}
        p1 = {r["harness"]: r for r in view_scores["P1"] if r["task_id"] == task_id}
        if p0 and p1 and all(
            p0.get(h) and p1.get(h)
            and abs(p0[h]["raw"] - p1[h]["raw"]) < 1e-9
            for h in harnesses
        ):
            p0p1_same_rows.append(task_id)

    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "batch_id": getattr(results, "batch_id", ""),
        "harnesses": harnesses,
        "exclusion": dict((getattr(results, "diagnostics", None) or {}).get("本版剔除") or {}),
        "views": {
            view: {
                **VIEW_INFO[view],
                "rows": aggregates[view],
                "scores": view_scores[view],
                "tasks": task_views[view],
            }
            for view in VIEWS
        },
        "common_tasks": common_tasks,
        "planned_tasks": planned_tasks,
        "common_dimensions": {task: sorted(dims) for task, dims in common_dims.items()},
        "common_size_distribution": dict(common_size_distribution),
        "common_dimension_frequency": dict(common_dimension_frequency),
        "dimension_presence": dict(dimension_presence),
        "dimension_common": dict(dimension_common),
        "all_sets_equal_tasks": all_sets_equal,
        "p0p1_same_score_tasks": p0p1_same_rows,
        "reviewed_final_runs": sum(
            1
            for record in records
            for source in ("P1", "P2")
            if getattr(record.score_for(source), "official_reviewed", False)
        ),
        "models": _source_models(results),
        "tfp": tfp,
        "p2_sensitivity": p2_sensitivity,
        "manual_audit": manual,
        "hardgates": hardgate_rows,
        "p2_source": p2_source,
        "p2_source_label": SOURCE_LABEL[p2_source],
    }


def selftest() -> list[str]:
    problems: list[str] = []

    def expect(condition: bool, message: str) -> None:
        if not condition:
            problems.append(message)

    class _Gate:
        """最小 HardGate：TFP 只读 ``rule_id``。"""

        def __init__(self, rule_id: str):
            self.rule_id = rule_id

    class _Rec:
        """最小运行记录：只带 TFP 真正会读的字段。"""

        def __init__(self, run_id, harness, task_id, status, chain=None,
                     adopted_index=0, adopted="", telemetry=None, hardgates=()):
            self.run_id = run_id
            self.harness = harness
            self.task_id = task_id
            self.hardgates = list(hardgates)
            self.runlog = {
                "status": status,
                "attempts": {"chain": chain or [], "adopted_index": adopted_index,
                             "adopted": adopted},
                "telemetry": dict(telemetry or {}),
            }

    def attempt(name: str, outcome: str) -> dict[str, Any]:
        return {"attempt_id": name, "outcome": outcome, "evidence": f"{name}:{outcome}"}

    expect(_mean([1, 2, 3]) == 2, "均值计算错误")
    expect(_mean([]) is None, "空集合不应产生 0 分")
    expect(min(10, 10 * 5 / 30) == 1.6666666666666667, "TFP 扣分示例错误")
    expect(VIEWS == ("P0", "P1", "P2"), "三视角顺序被改动")

    # ① 环境故障 / 主动中断 / 补采成功都不算平台自身失败（§5 的三种豁免）。
    clean = _tfp([
        _Rec("r1", "Claude", "T1", "超时", [attempt("q01", "env_failure")], 1, "q01"),
        _Rec("r2", "Claude", "T2", "超时", [attempt("q01", "user_interrupt")], 1, "q01"),
        _Rec("r3", "Claude", "T3", "完成", [attempt("q01", "agent_failure"),
                                     attempt("q01.batch1", "normal_recollection")],
             2, "q01.batch1"),
    ], 30, 10.0, 10.0)
    expect(clean["by_harness"]["Claude"]["failures"] == 0,
           "环境故障/主动中断/补采成功被计成了平台失败")
    expect(clean["by_harness"]["Claude"]["deduction"] == 0.0,
           "不该扣分的情形仍然产生了扣分")
    expect(all(row["outcome"] != "" for row in clean["all_rows"]),
           "逐条运行没有留下归因结论（无法复核）")

    # ② 只有平台自身失败计入，且按**采用的那次尝试**归因。
    mixed = _tfp([_Rec("r4", "DSH", "T4", "超时",
                       [attempt("q01", "agent_failure")], 1, "q01")], 30, 10.0, 10.0)
    expect(mixed["by_harness"]["DSH"]["failures"] == 1, "平台自身失败没有被计入")
    expect(mixed["by_harness"]["DSH"]["deduction"] == round(10 * 1 / 30, 4),
           "TFP 扣分公式（min(Dmax, λ·F/N)）变了")
    expect(len(mixed["by_harness"]["DSH"]["rows"]) == 1,
           "计入失败的运行没有留档")
    expect("agent_failure" in mixed["by_harness"]["DSH"]["rows"][0]["outcome"],
           "留档里没有归因结论")

    # ③ 老批次（runlog 没有尝试链）里，**终态串本身就是证据**（§5.1）：窗口用完的
    #    超时是可复核的平台侧事实，不能记成「原因不明」静默放过。
    legacy = _tfp([
        _Rec("r5", "Codex", "T5", "超时"),
        _Rec("r6", "Codex", "T6", "完成（有告警）"),
        _Rec("r7", "Codex", "T7", ""),
    ], 30, 10.0, 10.0)
    expect(legacy["by_harness"]["Codex"]["failures"] == 1,
           "老批次的终态超时没有被计成平台自身失败（#2：窗口用完就是答不了）")
    expect(legacy["all_rows"][0]["attribution"] == "status_fallback",
           "老批次兜底归因的标记丢了")
    expect(legacy["all_rows"][1]["outcome"] == "completed",
           "「完成（有告警）」被当成了未归因")
    expect(len(legacy["undetermined"]) == 1,
           "完全没有状态、无法归因的运行没有进未归因清单")

    # ④ 老批次里的环境／用户证据仍然豁免，不被终态串连坐。
    exempt = _tfp([
        _Rec("r8", "Claude", "T8", "超时", telemetry={"error": "gateway 502"}),
        _Rec("r9", "Claude", "T9", "失败", telemetry={"error": "用户中断"}),
    ], 30, 10.0, 10.0)
    expect(exempt["by_harness"]["Claude"]["failures"] == 0,
           "老批次里的环境／用户故障被当成了平台失败")

    # ⑤ 跑满上限的题目已由确定性门禁按 0 分收口，不重复计入失败扣分。
    from eval_suite.pipeline import EXHAUSTED_GATE_RULE_ID
    exhausted = _tfp([
        _Rec("r10", "DSH", "T10", "超时",
             hardgates=[_Gate(EXHAUSTED_GATE_RULE_ID)]),
    ], 30, 10.0, 10.0)
    expect(exhausted["by_harness"]["DSH"]["failures"] == 0,
           "跑满上限的题目被重复计入了失败扣分")
    expect(exhausted["all_rows"][0]["outcome"] == "exhausted_zero",
           "跑满上限的题目没有留下可区分的归因")

    # ⑥ R = F/N 里的 N 是**计划题数**，不是写死的 30（多题集合并后是 62）。
    merged = _tfp([
        _Rec("r11", "Claude", "T11", "超时", [attempt("q01", "agent_failure")], 1, "q01"),
        _Rec("r12", "Claude", "T12", "超时", [attempt("q01", "agent_failure")], 1, "q01"),
    ], 62, 10.0, 10.0)
    expect(merged["by_harness"]["Claude"]["failures"] == 2, "合并题集时失败数统计错误")
    expect(merged["by_harness"]["Claude"]["deduction"]
           == round(min(10.0, 10.0 * 2 / 62), 4),
           "R = F/N 没有用计划题数 N")
    expect(merged["planned_tasks"] == 62, "计划题数没有随输入走")
    return problems
