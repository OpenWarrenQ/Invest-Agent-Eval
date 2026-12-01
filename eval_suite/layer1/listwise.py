"""Layer 1B 汇总视角（listwise）：把逐题的三份候选收敛成一张三平台对比表。

``comparison``（方案 §10 的 Layer 1B）回答的是**单题**的相对关系：同一道题的多份
匿名交付，谁更符合用户要求、差在哪个维度、有没有达到最低交付线。它刻意不产出平台
级结论——比较名次不许换算成分（§10.6），所以逐题结果是关系而不是分数。

但评测报告要交付的是**三个 Agent 一次对比**的结论：整批题上谁更稳、谁在哪类题上
更强、谁没达到最低交付线。这份汇总就是本模块的职责，它只做两件事：

1. **还原身份**：用 ``identity_map`` 把 ``C01`` 换回真实平台与 run_id。汇总层是
   产物里唯一允许做这件事的地方；比较包内必须继续匿名（§10.3）。
2. **计数而不计分**：把逐题关系累加成「同题最优次数 / 两两胜场 / 达标次数」。绝不
   折算成 0—5 或 0—100（§10.6），也绝不把 ``conflict`` 与 ``unresolved`` 算进任何
   分子——这两种状态的含义正是"没有结论"。

三条与 Layer 1B 同源的硬边界在汇总层同样成立：

* ``conflict``（评委之间反向，或最优集合不同）不产生 ``best``，只计入冲突数；
* ``unresolved``（一位说了、另一位没说）不计入胜场，也不写成并列（§10.6）；
* 名次只用于排平台，不参与任何加权分，也不生成新的绝对分。

产物：``05_evaluation/layer1b_summary.json``（机器可读）。报告与命令行共用同一份
:func:`build_view` 结果，避免两处各算一遍导致口径分叉。
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from eval_suite.core import layers as L
from eval_suite.core import config

SCHEMA_VERSION = "harness-layer1b-summary/1.0.0"
SUMMARY_NAME = "layer1b_summary.json"

#: 汇总的上游产物（Layer 1B 比较结果），也是报告链路按固定名寻找它的依据。
SOURCE_NAME = "layer1b_comparison.json"

#: §10.5 的"有结论"状态：只有它们才允许产生 ``best``。
#: ``single_judge`` 是单评委口径：比较只产出相对次序，单评委的排序直接采信。
DECIDED_ALIGNMENTS = ("single_judge", "strong_consensus", "partial_consensus")

ALIGNMENT_CN: dict[str, str] = {
    "single_judge": "单评委",
    "strong_consensus": "强一致",
    "partial_consensus": "部分一致",
    "weak_consensus": "弱一致",
    "conflict": "冲突·不下结论",
    "risk_conflict": "风险冲突·待核验",
    "unresolved": "未决·证据不足",
}

ELIGIBILITY_CN: dict[str, str] = {"formal": "正式", "limited": "受限", "blocked": "被阻断"}


def alignment_cn(status: str) -> str:
    return ALIGNMENT_CN.get(status, status or "—")


def harness_of(run_id: str, run_harness: Mapping[str, str] | None = None) -> str:
    """``run_id`` -> 平台名。

    优先用调用方给的映射：``EvalResults`` 里的 ``run_id -> harness`` 是权威来源。
    没有映射时退回 run_id 前缀（``Claude-LEG-001-009`` -> ``Claude``），这样本模块可以脱离
    报告链路独立自检，也不会因为缺一张映射表就把整组候选标成"未知"。

    退回时按**已知平台名里最长的那一个**匹配。切第一个连字符在 ``OpenClaw-Codex``
    上会得到 ``OpenClaw``——同题最优次数、两两胜场
    会被记到**另一家**头上，而报告照样出分。
    """
    if run_harness:
        known = run_harness.get(run_id)
        if known:
            return str(known)
    text = str(run_id)
    matched = [h for h in set(config.HARNESSES) | set(config.BATCH_HARNESSES)
               if text.startswith(f"{h}-")]
    if matched:
        return max(matched, key=len)
    return text.split("-")[0] if "-" in text else text


def _relations(raw: Any, h: Callable[[Any], str]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for row in raw or ():
        if not isinstance(row, Mapping):
            continue
        better, worse = row.get("better"), row.get("worse")
        if better is None or worse is None:
            continue
        out.append({"better": h(better), "worse": h(worse)})
    return out


def _pairs(raw: Any, h: Callable[[Any], str]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for row in raw or ():
        if not isinstance(row, Mapping):
            continue
        left, right = row.get("a"), row.get("b")
        if left is None or right is None:
            continue
        out.append({"a": h(left), "b": h(right)})
    return out


def _agreed_best(alignment: str, order: Sequence[Sequence[str]], first: Mapping[str, Any],
                 h: Callable[[Any], str]) -> list[str]:
    """有结论组的"最优集合"。冲突 / 未决状态一律返回空。

    只认 ``overall.ranking_groups`` 的第一组：那正是
    ``comparison.alignment_status`` 用来判 ``conflict`` / ``partial_consensus`` 的
    同一个量。这里不重新发明判据，只是把它从标签翻译成平台名。单评委时
    ``judges`` 只有一项，直接取该评委的最优集合。
    """
    if alignment not in DECIDED_ALIGNMENTS:
        return []
    sets: list[list[str]] = []
    for judge in first.get("judges") or ():
        block = (judge or {}).get("overall") or {}
        groups = [g for g in (block.get("ranking_groups") or []) if isinstance(g, list) and g]
        if groups:
            sets.append(sorted({h(x) for x in groups[0]}))
    agreed = [s for s in sets if s]
    if agreed and all(s == agreed[0] for s in agreed):
        return list(agreed[0])
    return sorted(order[0]) if order else []


def build_view(
    payload: Mapping[str, Any],
    *,
    run_harness: Mapping[str, str] | None = None,
    harnesses: Sequence[str] = (),
) -> dict[str, Any]:
    """把 ``layer1b_comparison.json`` 汇总成报告用的 listwise 视图（纯函数）。"""
    identity_map = payload.get("identity_map") or {}
    # 优先用生产者显式声明的人数：占位 Judge（mock）没有 ``judge_bindings``，
    # 但那一位评委是真的在跑，报告里的「单评委」提示不该因此消失。
    judge_count = int(payload.get("judge_count")
                      or len(payload.get("judge_bindings") or []))
    questions: list[dict[str, Any]] = []

    for group in payload.get("groups") or ():
        if not isinstance(group, Mapping):
            continue
        rounds = group.get("rounds") or ()
        first = rounds[0] if rounds and isinstance(rounds[0], Mapping) else {}
        raw_labels = first.get("candidate_labels") or identity_map.get(
            str(group.get("comparison_id"))) or {}
        labels = {str(k): str(v) for k, v in raw_labels.items()}

        def h(label: Any, _labels=labels) -> str:
            text = str(label)
            return harness_of(_labels.get(text, text), run_harness)

        def h_run(run_id: Any) -> str:
            return harness_of(str(run_id), run_harness)

        overall = first.get("overall") or {}
        order = [
            [h(x) for x in grp]
            for grp in (overall.get("ranking_groups") or ())
            if isinstance(grp, list) and grp
        ]
        alignment = str(group.get("alignment_status") or "")

        acceptability = []
        for row in first.get("acceptability") or ():
            if not isinstance(row, Mapping):
                continue
            meets = row.get("meets_minimum")
            acceptability.append({
                "harness": h(row.get("candidate")),
                "meets_minimum": None if meets is None else bool(meets),
                "agreement": str(row.get("agreement") or ""),
            })

        dimensions = []
        for metric_id in L.COMPARISON_METRICS:
            block = (first.get("per_dimension") or {}).get(metric_id) or {}
            rel = _relations(block.get("established_relations"), h)
            unresolved_n = len(_pairs(block.get("unresolved_relations"), h))
            if not rel and not unresolved_n:
                continue
            dimensions.append({
                "metric_id": metric_id,
                "name_cn": L.DIMENSION_CN.get(metric_id, metric_id),
                "relations": rel,
                "unresolved": unresolved_n,
            })

        # 评委形成结论才产生"最优集合"：单评委时就是该评委的最优集合，多评委时要求
        # 各评委的最优集合一致。``order`` 只有强一致组才有完整排序，但"部分一致"同样
        # 确立了最优集合——两者都算"形成结论"，只是后者不排完整名次。
        best = _agreed_best(alignment, order, first, h)

        questions.append({
            "task_id": str(group.get("task_id") or ""),
            "comparison_id": str(group.get("comparison_id") or ""),
            "replicate_id": str(group.get("replicate_id") or ""),
            "candidate_set_version": str(group.get("candidate_set_version") or ""),
            "alignment": alignment,
            "alignment_cn": alignment_cn(alignment),
            "decided": bool(best),
            "order": order,
            "best": best,
            "relations": _relations(overall.get("established_relations"), h),
            "unresolved": _pairs(overall.get("unresolved_relations"), h),
            "acceptability": acceptability,
            "eligibility": [
                {"harness": h(label), "eligibility": str(state)}
                for label, state in sorted((group.get("eligibility") or {}).items())
            ],
            "excluded": [
                {
                    "harness": str(item.get("harness") or h_run(item.get("run_id"))),
                    "status": str(item.get("status") or ""),
                }
                for item in (group.get("excluded_candidates") or ())
                if isinstance(item, Mapping)
            ],
            "dimensions": dimensions,
            "tradeoff": str(overall.get("tradeoff") or ""),
        })

    # ---- 平台计分板：计数，不计分 -----------------------------------------
    tally: dict[str, dict[str, Any]] = {}

    def slot(name: str) -> dict[str, Any]:
        return tally.setdefault(name, {
            "harness": name, "rank": 0, "compared": 0, "top": 0, "wins": 0,
            "losses": 0, "net": 0, "meets_minimum": 0, "below_minimum": 0,
            "undecided_minimum": 0, "excluded": 0, "eligibility": {},
        })

    for name in harnesses:
        slot(str(name))
    for question in questions:
        for row in question["eligibility"]:
            entry = slot(row["harness"])
            entry["compared"] += 1
            counts = entry["eligibility"]
            counts[row["eligibility"]] = counts.get(row["eligibility"], 0) + 1
        for name in question["best"]:
            slot(name)["top"] += 1
        for rel in question["relations"]:
            slot(rel["better"])["wins"] += 1
            slot(rel["worse"])["losses"] += 1
        for row in question["acceptability"]:
            entry = slot(row["harness"])
            if row["meets_minimum"] is True:
                entry["meets_minimum"] += 1
            elif row["meets_minimum"] is False:
                entry["below_minimum"] += 1
            else:
                entry["undecided_minimum"] += 1
        for row in question["excluded"]:
            slot(row["harness"])["excluded"] += 1

    def sort_key(entry: Mapping[str, Any]) -> tuple:
        return (-int(entry["top"]), -int(entry["wins"] - entry["losses"]),
                -int(entry["wins"]), int(entry["losses"]), str(entry["harness"]))

    ranked = sorted(tally.values(), key=sort_key)
    rank, previous = 0, None
    for index, entry in enumerate(ranked, start=1):
        key = sort_key(entry)
        if key != previous:
            rank, previous = index, key
        entry["rank"] = rank
        entry["net"] = int(entry["wins"]) - int(entry["losses"])

    names = [entry["harness"] for entry in ranked]
    pairwise: dict[str, dict[str, int]] = {
        a: {b: 0 for b in names if b != a} for a in names
    }
    for question in questions:
        for rel in question["relations"]:
            if rel["better"] in pairwise and rel["worse"] in pairwise[rel["better"]]:
                pairwise[rel["better"]][rel["worse"]] += 1

    alignment_counts: dict[str, int] = {}
    for question in questions:
        status = question["alignment"]
        alignment_counts[status] = alignment_counts.get(status, 0) + 1

    decided = sum(1 for q in questions if q["decided"])
    conflicted = alignment_counts.get("conflict", 0) + alignment_counts.get("risk_conflict", 0)
    excluded_total = sum(entry["excluded"] for entry in ranked)

    notes = [
        "同题最优次数只统计形成结论的比较组（单评委 / 强一致 / 部分一致）；"
        "冲突组不下结论，也不计入同题最优次数。",
        "比较名次不折算为 0—5 或 0—100 分（§10.6），也不参与任何加权总分。",
        "未知不等于并列：unresolved 关系不写成并列。",
    ]
    if judge_count == 1:
        notes.append(
            "本批 Layer 1B 为单评委比较（无第二位评委交叉核验）：single_judge 组"
            "直接采信该评委的相对关系；它仍是相对视角，不产生分数、不进加权总分。"
        )
    if conflicted:
        notes.append(f"{conflicted} 个比较组因评委冲突未形成排序，不写入同题最优计数。")
    if excluded_total:
        notes.append(
            f"{excluded_total} 份候选因未形成实质交付被阻断（blocked），按 §10.2 "
            "不自动排最后、单独留痕。"
        )
    unmet = [(entry["harness"], entry["below_minimum"]) for entry in ranked
             if entry["below_minimum"]]
    if unmet:
        notes.append(
            "存在未达最低交付线的记录："
            + "、".join(f"{name} {count} 组" for name, count in unmet)
            + "；相对第一不等于合格（§10.6）。"
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "source": "layer1b_comparison.json",
        "prompt_version": str(payload.get("prompt_version") or ""),
        "judge_mode": str(payload.get("judge_mode") or ""),
        "judge_count": judge_count,
        "anonymisation": {
            "residual_hints": len((payload.get("anonymisation") or {}).get("residual_hints") or []),
        },
        "counts": {
            "groups": len(questions),
            "decided_groups": decided,
            "conflicted_groups": conflicted,
            "unresolved_groups": alignment_counts.get("unresolved", 0)
                                 + alignment_counts.get("weak_consensus", 0),
            "excluded_candidates": excluded_total,
        },
        "alignment_counts": alignment_counts,
        "questions": questions,
        "scoreboard": ranked,
        "pairwise": pairwise,
        "notes": notes,
    }


def write_summary(view: Mapping[str, Any], out_dir: str | Path, *, prefix: str = "") -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    name = f"{prefix}_{SUMMARY_NAME}" if prefix else SUMMARY_NAME
    path = out / name
    path.write_text(json.dumps(view, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def console_lines(view: Mapping[str, Any]) -> list[str]:
    """命令行摘要。列宽固定，便于和跑批覆盖表并排看。"""
    counts = view.get("counts") or {}
    header = (f"三平台 listwise 汇总：{counts.get('groups', 0)} 组，"
              f"{counts.get('decided_groups', 0)} 组形成结论，"
              f"{counts.get('conflicted_groups', 0)} 组冲突，"
              f"{counts.get('unresolved_groups', 0)} 组未决")
    lines = [header]
    if not view.get("questions"):
        lines.append("  （没有可比较的组）")
        return lines
    lines.append(f"  {'平台':<8}{'名次':<6}{'同题最优':<10}{'胜-负':<10}"
                 f"{'达标/未达标/未决':<20}{'被阻断':<8}")
    for entry in view.get("scoreboard") or ():
        record = f"{entry['meets_minimum']}/{entry['below_minimum']}/{entry['undecided_minimum']}"
        lines.append(
            f"  {entry['harness']:<8}{entry['rank']:<6}{entry['top']:<10}"
            f"{str(entry['wins']) + '-' + str(entry['losses']):<10}{record:<20}"
            f"{entry['excluded']:<8}"
        )
    for question in view.get("questions") or ():
        if question["order"]:
            verdict = " > ".join("+".join(grp) for grp in question["order"])
        elif question["best"]:
            verdict = "+".join(question["best"]) + f"（{question['alignment_cn']}）"
        else:
            verdict = f"[{question['alignment_cn']}]"
        lines.append(f"    {question['task_id']:<12}{verdict}")
    return lines


def selftest() -> list[str]:
    """断言汇总口径，不依赖任何批次产物。"""
    problems: list[str] = []
    payload = {
        "schema_version": "harness-layer1b/1.0.0",
        "prompt_version": "deadbeef",
        "identity_map": {
            "T1": {"C01": "Claude-T1-1", "C02": "Codex-T1-1", "C03": "DSH-T1-1"},
            "T2": {"C01": "Claude-T2-1", "C02": "Codex-T2-1", "C03": "DSH-T2-1"},
        },
        "groups": [
            {
                "comparison_id": "T1", "task_id": "T1", "replicate_id": "1",
                "candidate_set_version": "v1+T1+3",
                "eligibility": {"C01": "formal", "C02": "formal", "C03": "limited"},
                "excluded_candidates": [],
                "alignment_status": "strong_consensus",
                "rounds": [{
                    "candidate_labels": {"C01": "Claude-T1-1", "C02": "Codex-T1-1",
                                         "C03": "DSH-T1-1"},
                    "per_dimension": {
                        "L1_CORRECTNESS": {
                            "ranking_groups": [["C02"], ["C01", "C03"]],
                            "established_relations": [
                                {"better": "C02", "worse": "C01", "reason": ""},
                                {"better": "C02", "worse": "C03", "reason": ""}],
                            "unresolved_relations": [],
                        },
                    },
                    "overall": {
                        "ranking_groups": [["C02"], ["C01", "C03"]],
                        "established_relations": [
                            {"better": "C02", "worse": "C01", "reason": ""},
                            {"better": "C02", "worse": "C03", "reason": ""}],
                        "unresolved_relations": [],
                        "tradeoff": "T1 取舍",
                    },
                    "acceptability": [
                        {"candidate": "C01", "meets_minimum": True, "agreement": "两位一致"},
                        {"candidate": "C02", "meets_minimum": True, "agreement": "两位一致"},
                        {"candidate": "C03", "meets_minimum": True, "agreement": "两位一致"}],
                    "judges": [
                        {"judge_id": "J1", "overall": {"ranking_groups": [["C02"], ["C01", "C03"]]}},
                        {"judge_id": "J2", "overall": {"ranking_groups": [["C02"], ["C01", "C03"]]}}],
                }],
            },
            {
                "comparison_id": "T2", "task_id": "T2", "replicate_id": "1",
                "candidate_set_version": "v1+T2+3",
                "eligibility": {"C01": "formal", "C02": "formal", "C03": "blocked"},
                "excluded_candidates": [
                    {"run_id": "DSH-T2-1", "harness": "DSH", "eligibility": "blocked",
                     "status": "失败"}],
                "alignment_status": "conflict",
                "rounds": [{
                    "candidate_labels": {"C01": "Claude-T2-1", "C02": "Codex-T2-1"},
                    "per_dimension": {},
                    "overall": {
                        "ranking_groups": [],
                        "established_relations": [{"better": "C01", "worse": "C02", "reason": ""}],
                        "unresolved_relations": [{"a": "C01", "b": "C03", "reason": ""}],
                        "tradeoff": "",
                    },
                    "acceptability": [
                        {"candidate": "C01", "meets_minimum": True, "agreement": "两位一致"},
                        {"candidate": "C02", "meets_minimum": False, "agreement": "两位一致"}],
                    "judges": [
                        {"judge_id": "J1", "overall": {"ranking_groups": [["C01"], ["C02"]]}},
                        {"judge_id": "J2", "overall": {"ranking_groups": [["C02"], ["C01"]]}}],
                }],
            },
        ],
    }
    view = build_view(payload, harnesses=["Claude", "Codex", "DSH"])
    by_task = {q["task_id"]: q for q in view["questions"]}

    if by_task["T1"]["best"] != ["Codex"]:
        problems.append(f"强一致组的最优集合应还原成平台名：{by_task['T1']['best']}")
    if by_task["T1"]["order"] != [["Codex"], ["Claude", "DSH"]]:
        problems.append(f"排序应映射到平台名：{by_task['T1']['order']}")
    if by_task["T2"]["best"]:
        problems.append("冲突组不得产生最优集合（否则把'没结论'当成结论）")
    if by_task["T2"]["decided"]:
        problems.append("冲突组不得标记为已形成结论")
    if [(r["better"], r["worse"]) for r in by_task["T2"]["relations"]] != [("Claude", "Codex")]:
        problems.append("冲突组只保留评委共同确立的关系")

    board = {entry["harness"]: entry for entry in view["scoreboard"]}
    if board["Codex"]["top"] != 1 or board["Codex"]["wins"] != 2:
        problems.append(f"Codex 计数错误：{board['Codex']}")
    if board["Claude"]["wins"] != 1 or board["Claude"]["losses"] != 1:
        problems.append(f"Claude 计数错误：{board['Claude']}")
    if board["DSH"]["excluded"] != 1:
        problems.append("被阻断的候选必须单独留痕（§10.2）")
    if board["Codex"]["rank"] != 1:
        problems.append("名次应由（同题最优，胜-负）推出")
    if view["pairwise"]["Claude"]["Codex"] != 1 or view["pairwise"]["Codex"]["Claude"] != 1:
        problems.append(f"两两矩阵错误：{view['pairwise']}")
    if view["counts"]["decided_groups"] != 1 or view["counts"]["conflicted_groups"] != 1:
        problems.append(f"组计数错误：{view['counts']}")

    for question in view["questions"]:
        for key in question:
            if "score" in key:
                problems.append(f"汇总层不得产出分数字段：{key}")

    # 单评委：single_judge 必须算"形成结论"，否则整层白跑。
    single_payload = {
        "judge_bindings": [{"judge_id": "C1"}],
        "identity_map": {"T1": {"C01": "Claude-T1-1", "C02": "Codex-T1-1"}},
        "groups": [{
            "comparison_id": "T1", "task_id": "T1", "replicate_id": "1",
            "candidate_set_version": "v1+T1+2",
            "eligibility": {"C01": "formal", "C02": "formal"},
            "excluded_candidates": [],
            "alignment_status": "single_judge",
            "rounds": [{
                "candidate_labels": {"C01": "Claude-T1-1", "C02": "Codex-T1-1"},
                "per_dimension": {},
                "overall": {
                    "ranking_groups": [["C01"], ["C02"]],
                    "established_relations": [{"better": "C01", "worse": "C02", "reason": ""}],
                    "unresolved_relations": [], "tradeoff": "",
                },
                "acceptability": [],
                "judges": [{"judge_id": "C1",
                            "overall": {"ranking_groups": [["C01"], ["C02"]]}}],
            }],
        }],
    }
    single = build_view(single_payload, harnesses=["Claude", "Codex"])
    if single["counts"]["decided_groups"] != 1:
        problems.append(f"单评委组未形成结论：{single['counts']}")
    if (single["questions"][0]["best"] if single["questions"] else []) != ["Claude"]:
        problems.append("单评委组的最优集合未取该评委的第一并列组")
    return problems
