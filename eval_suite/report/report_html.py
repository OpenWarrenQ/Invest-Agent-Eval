"""Self-contained HTML report.

No charting library is available in this environment, and the frozen reports
are self-contained too, so every figure is written as inline SVG with a small
amount of hand-rolled geometry.  The output is a single file with no external
requests: it can be mailed, archived and opened offline.

The report is laid out as a tabbed narrative rather than a flat list of charts,
because the numbers only mean something next to the conditions that produced
them: a ranking invites the reader to stop at the ranking, while a verdict card
that names the leader *and* the reason the leader is not conclusive sends them
to the evidence.  Five tabs -- 总览 / 平台对比 / 逐题 / 客观计量 / 方法与限制 --
keep that order, and the same sections stay readable with scripting disabled
(the ``js`` class that hides inactive tabs is added by an inline script, so a
reader without JavaScript sees every section stacked in one page).

Everything narrative is *derived* from :class:`~eval_suite.scoring.results.EvalResults`,
never authored: which platform leads, whether the two perspectives agree, which
dimension separates them, what the run cannot support.  A hand-written sentence
would keep asserting last round's conclusion after the data changed.

Figures, in order:

1. headline score ranking for both perspectives
2. per-dimension radar, one polygon per platform
3. effect-versus-cost Pareto scatter (log cost axis when the spread demands it)
4. Direct-versus-Dynamic grouped bars
5. per-question score heat map
6. efficiency utilisation against the frozen per-task budget
7. objective measurement table (latency, tokens, tool calls, cost)

Colour is used as a redundant channel only -- every series is also labelled in
text -- so the report stays readable when printed in greyscale or viewed by a
reader who cannot distinguish the hues.
"""
from __future__ import annotations

import html
import json
import math
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from eval_suite.core import config
from eval_suite.core import deliverables as DELIV
from eval_suite.layer2 import layer2_report as L2R
from eval_suite.core import usage_cost as UC
from eval_suite.ingest.runlog import fresh_and_cached
from eval_suite.core.scoring_inputs import SCORING_INPUTS
from eval_suite.report.task_seq import seq_tag
from eval_suite.scoring.results import (
    EvalResults,
    PERSPECTIVE_TITLE,
    PERSPECTIVES,
    RunRecord,
    gold_scope_note,
    weight_range,
)

# --------------------------------------------------------------------------
# Palette and type scale
# --------------------------------------------------------------------------

HARNESS_COLOURS = {
    "Codex": "#b4552a",
    "Claude": "#8c3a52",
    "DSH": "#3f7d5c",
    # 本机 OpenClaw CLI + codex 插件底座，用独立紫色。
    "OpenClaw-Codex": "#6b4c9a",
    # WorkBuddy（本机 codebuddy CLI）。橄榄金，区别于云端几家的冷色。
    "WorkBuddy": "#8a6d1f",
}
_FALLBACK_COLOURS = ["#6b4c9a", "#8a6d1f", "#2b6f74", "#8c3a52"]

INK = "#1f2933"
MUTED = "#5c6b7a"
GRID = "#dfe4ec"
PANEL = "#f7f9fc"
BORDER = "#c9d2de"

#: 逐题分数矩阵的分段配色，``(下界, 上界（不含）, 底色, 字色)``，上界 ``None`` = 无上限。
#: 正式分是**百分制**，所以按分数段上色。旧实现是一条 6 档顺序色带、拿
#: ``int(round(score))`` 当下标——任何 4.5 分以上的格子都会撞到最后一档，
#: 整张矩阵实际上是一个深绿，看不出差异（这是本次改成显式分数段的原因）。
SCORE_BANDS: list[tuple[float, float | None, str, str]] = [
    (0.0, 30.0, "#b23a48", "#ffffff"),    # 红：＜30
    (30.0, 60.0, "#e8bd3c", INK),         # 黄：30—60
    (60.0, 80.0, "#2f6f9f", "#ffffff"),   # 蓝：60—80
    (80.0, 90.0, "#1f9aa8", "#ffffff"),   # 青：80—90
    (90.0, None, "#2f7d52", "#ffffff"),   # 绿：≥90
]

#: 矩阵图例的文字，顺序与 :data:`SCORE_BANDS` 一一对应。
SCORE_BAND_LABELS = ["<30", "30—60", "60—80", "80—90", "≥90"]

#: Accent per platform, so a card can carry ``style="--c:var(--codex)"``.
HARNESS_VAR = {"Codex": "--codex", "Claude": "--claude", "DSH": "--dsh",
               "OpenClaw-Codex": "--openclaw",
               "WorkBuddy": "--workbuddy"}

#: Tabs, in order.  ``key`` is the DOM id and the ``data-view`` value.
VIEWS = [
    # 三视角（「测评优化事项汇总」第 2 条）作为默认落点：本报告的第一结论页
    # 由旧的「审阅一 / 审阅二」并列改为 P0 / P1 / P2 三视角。
    ("threeviews", "三视角"),
    ("overview", "总览"),
    ("platforms", "平台对比"),
    ("listwise", "相对比较"),
    ("layer2", "过程质量"),
    ("layer3", "评测有效性"),
    ("tasks", "逐题工作台"),
    ("metrics", "客观计量"),
    ("cost", "成本总账"),
    ("method", "方法与限制"),
]

#: Statuses that mean a dimension produced no positive score.  Kept as a set
#: because the report groups them into one "缺口" tally and readers should not
#: have to know the difference between "not observed" and "not applicable".
UNSCORED_STATUSES = {
    "not_observed",
    "not_applicable",
    "unscorable_missing_evidence",
    "pending_adjudication",
}

STATUS_CN = {
    "scored": "已评分",
    "not_observed": "未观测到",
    "not_applicable": "不适用",
    "unscorable_missing_evidence": "不可评分—证据不足",
    "pending_adjudication": "待人工裁决",
    "adjudicated": "已裁决（受限）",
    "not_scorable": "不可评—无实质答案",
    "excluded_by_policy": "本视角排除",
}


def run_status_cn(score: Any) -> str:
    """运行级状态文案。与 Excel 侧 ``report_excel._result_status_cn`` 同一口径。

    ``pending_adjudication`` 内部是一个状态串，但报告上要分两种说法：Judge 候选
    是**待办**（还没裁，正式分仍是未封顶的原始分），确定性门禁是**结论**
    （已按规则生效）。两者写成同一句，读者会去人工表里找一条根本不存在的待办。
    """
    if score is None:
        return "—"
    if (score.result_status == "pending_adjudication"
            and score.hardgate
            and all(getattr(f, "deterministic", False) for f in score.hardgate)):
        return "已生效·确定性门禁"
    return STATUS_CN.get(score.result_status, score.result_status or "—")


def harness_colour(harness: str, order: Sequence[str]) -> str:
    if harness in HARNESS_COLOURS:
        return HARNESS_COLOURS[harness]
    index = list(order).index(harness) if harness in order else 0
    return _FALLBACK_COLOURS[index % len(_FALLBACK_COLOURS)]


def harness_accent(harness: str) -> str:
    return f"var({HARNESS_VAR.get(harness, '--violet')})"


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""))


#: 被评测平台的**展示名**：同一个模型在不同网关/字段下的写法收敛成一个名字。
#: ``deepseek-v4.1-flash`` / ``deepseek-v4.1-flash-huoshan`` / 带日期后缀的
#: ``deepseek-v4-1-flash-260910`` 指的是**同一个模型**，报告里统一显示为
#: ``DeepSeek-V4.1-Flash``。归一规则由 ``config.canonical_model`` 一处定义，
#: 报告展示与 Layer 3 有效性判定共用，不会各说各话。
_HARNESS_MODEL_DISPLAY = config.CANONICAL_HARNESS_MODEL


def _display_model(name: Any) -> str:
    return config.canonical_model(name)


#: 正文里出现的同一个模型家族（含日期后缀、huoshan 变体），连同标点一起抓。
_MODEL_TOKEN_RE = re.compile(
    r"deepseek[\s_.\-]*v[\s_.\-]*4[\s_.\-]*1[\s_.\-]*flash[A-Za-z0-9.\-]*", re.I)


def _display_model_text(text: Any) -> str:
    """把整段正文里的 DeepSeek-V4.1-Flash 家族写法替换成统一展示名。"""
    return _MODEL_TOKEN_RE.sub(_HARNESS_MODEL_DISPLAY, str(text if text is not None else ""))


def _md_bold(html_text: str) -> str:
    """把报告正文里的 `**强调**` 渲染成加粗标签。

    只在本报告自己撰写的行文上调用；内嵌的 runlog 数据走独立的 script 载荷，
    不经过这里，因此不会误伤答案原文里的 Markdown 记号。
    """
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", html_text, flags=re.S)


def _num(value: Any, digits: int = 2) -> str:
    if value is None or value == "":
        return "—"
    try:
        return f"{float(value):,.{digits}f}"
    except (TypeError, ValueError):
        return _esc(value)


def _score_band(score: float | None) -> tuple[str, str]:
    """正式分 → ``(底色, 字色)``。

    ``None`` = 这一格没有可评分的正式分（含"不可评"）：给中性浅灰，与任何分数段
    都区分得开。分数落不到任何一段（负数、NaN）时退回第一段，不倒挂成"最好"。
    """
    if score is None:
        return "#eef1f6", MUTED
    for low, high, fill, ink in SCORE_BANDS:
        if score >= low and (high is None or score < high):
            return fill, ink
    return SCORE_BANDS[0][2], SCORE_BANDS[0][3]


def _score_band_legend() -> str:
    """矩阵下方的分数段图例。读的是 :data:`SCORE_BANDS` 本身，改了配色不会对不上。"""
    items = "".join(
        f'<span><i class="swatch" style="background:{fill}"></i>{_esc(label)}</span>'
        for label, (_low, _high, fill, _ink) in zip(SCORE_BAND_LABELS, SCORE_BANDS)
    )
    return f'<div class="legend">{items}</div>'


def _truncate(text: Any, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


# --------------------------------------------------------------------------
# Derivations -- every narrative claim in the report is computed here
# --------------------------------------------------------------------------

def platform_order(results: EvalResults) -> list[str]:
    return sorted({r.harness for r in results.records}) or list(config.HARNESSES)


def summary_rows(results: EvalResults, perspective: str) -> list[dict[str, Any]]:
    """Ranked per-platform rows for one perspective, leader first."""
    return list(results.perspectives.get(perspective) or [])


def dimension_series(results: EvalResults, order: Sequence[str]) -> dict[str, dict[str, float]]:
    """Mean final score per dimension per platform, from perspective one."""
    series: dict[str, dict[str, float]] = {}
    for harness in order:
        totals: dict[str, list[float]] = {}
        for record in results.records:
            if record.harness != harness:
                continue
            score = record.score_for("P1")
            if score is None:
                continue
            for dimension in score.dimensions:
                if dimension.final_score is not None:
                    totals.setdefault(dimension.dimension, []).append(dimension.final_score)
        series[harness] = {d: sum(v) / len(v) for d, v in totals.items()}
    return series


def headline(results: EvalResults) -> dict[str, Any]:
    """The one-paragraph answer: who leads, by how much, and does it hold.

    ``conclusive`` is deliberately strict.  A leader is only called conclusive
    when both perspectives name the same platform *and* the margin over the
    runner-up is wider than the run-to-run noise this design can bound -- which,
    with one run per cell, is nothing at all.  So the flag is really "both
    perspectives agree"; the wording says so rather than overclaiming.
    """
    p1 = summary_rows(results, "P1")
    p2 = summary_rows(results, "P2")
    leader1 = p1[0] if p1 else {}
    leader2 = p2[0] if p2 else {}
    second1 = p1[1] if len(p1) > 1 else {}
    runs_per_cell = _runs_per_cell(results)
    margin = None
    if leader1.get("正式平均分") is not None and second1.get("正式平均分") is not None:
        margin = round(float(leader1["正式平均分"]) - float(second1["正式平均分"]), 2)
    return {
        "leader_p1": str(leader1.get("平台") or ""),
        "score_p1": leader1.get("正式平均分"),
        "leader_p2": str(leader2.get("平台") or ""),
        "score_p2": leader2.get("正式平均分"),
        "runner_up_p1": str(second1.get("平台") or ""),
        "margin_p1": margin,
        "agree": bool(leader1) and leader1.get("平台") == leader2.get("平台"),
        "repeats": runs_per_cell,
    }


def _runs_per_cell(results: EvalResults) -> int:
    cells: dict[tuple[str, str], int] = {}
    for record in results.records:
        cells[(record.task_id, record.harness)] = cells.get((record.task_id, record.harness), 0) + 1
    return max(cells.values()) if cells else 0


def task_mode(results: EvalResults, task_id: str) -> str:
    for record in results.records:
        if record.task_id == task_id:
            question = record.question
            if question and question.expected_mode:
                return question.expected_mode
            score = record.score_for("P1")
            if score and score.mode:
                return score.mode
    return ""


def task_flags(results: EvalResults, task_id: str) -> list[str]:
    """Which filter buckets a task belongs to, computed once for both renderers."""
    flags: list[str] = []
    records = [r for r in results.records if r.task_id == task_id]
    if any(
        score.hardgate
        for r in records
        for score in (r.score_for(p) for p in PERSPECTIVES)
        if score is not None
    ):
        flags.append("hardgate")
    winners = set()
    for perspective in PERSPECTIVES:
        best: tuple[float, str] | None = None
        for record in records:
            score = record.score_for(perspective)
            if score is None or score.official_score is None:
                continue
            if best is None or score.official_score > best[0]:
                best = (score.official_score, record.harness)
        if best:
            winners.add(best[1])
    if len(winners) > 1:
        flags.append("dispute")
    if any(
        score is not None and score.result_status == "not_scorable"
        for record in records
        for score in (record.score_for(p) for p in PERSPECTIVES)
    ):
        flags.append("not_scorable")
    if any(
        dimension.score_status in UNSCORED_STATUSES
        for record in records
        for dimension in (record.score_for("P1").dimensions if record.score_for("P1") else [])
    ):
        flags.append("gap")
    return flags


def unscored_summary(results: EvalResults) -> list[dict[str, Any]]:
    """Per-dimension tally of runs that produced no positive score, and why."""
    rows: dict[str, dict[str, Any]] = {}
    for record in results.records:
        score = record.score_for("P1")
        if score is None:
            continue
        for dimension in score.dimensions:
            if dimension.final_score is not None:
                continue
            row = rows.setdefault(dimension.dimension, {
                "dimension": dimension.dimension,
                "dimension_cn": dimension.dimension_cn,
                "weight": set(),
                "statuses": {},
                "causes": set(),
                "runs": 0,
            })
            row["weight"].add(float(dimension.weight))
            row["statuses"][dimension.score_status] = row["statuses"].get(dimension.score_status, 0) + 1
            row["causes"].update(dimension.validator_root_causes)
            row["runs"] += 1
    out = sorted(rows.values(), key=lambda r: -r["runs"])
    for row in out:
        row["weight_text"] = weight_range(row["weight"])
    return out


def hardgate_tally(results: EvalResults, perspective: str = "P1") -> dict[str, int]:
    """Count candidates for one perspective.

    人工修正后 P1/P2 的裁决不再相同（审阅一确认 P0、审阅二可能驳回），
    混在一起数会把同一候选算成两个结论。
    """
    tally = {
        "P0": 0, "P1": 0, "confirmed": 0, "rejected": 0,
        "insufficient_evidence": 0, "pending": 0, "runs": 0,
    }
    for record in results.records:
        score = record.score_for(perspective)
        findings = (score.hardgate if score is not None and score.hardgate
                    else record.hardgates)
        for finding in findings:
            tally[finding.level] = tally.get(finding.level, 0) + 1
            decision = str(finding.human_decision or "pending")
            tally[decision if decision in tally else "pending"] += 1
        if findings:
            tally["runs"] += 1
    return tally


def manual_fix_summary(results: EvalResults) -> dict[str, Any]:
    """The reviewed-workbook overlay, if this report was regenerated from one."""
    data = (results.diagnostics or {}).get("人工修正") or {}
    return data if isinstance(data, dict) else {}


def platform_traits(series: dict[str, dict[str, float]]) -> dict[str, dict[str, list[tuple[str, float]]]]:
    """Per platform, the dimensions it sits above and below the batch mean.

    The comparison is against the mean of the platforms' own means, not against
    a fixed 3.0: the batch's absolute level is an artefact of the rubric, while
    the spread between platforms is the thing the reader is being asked about.
    """
    dimensions = sorted({d for values in series.values() for d in values})
    means = {
        d: sum(values[d] for values in series.values() if d in values)
        / max(1, sum(1 for values in series.values() if d in values))
        for d in dimensions
    }
    out: dict[str, dict[str, list[tuple[str, float]]]] = {}
    for harness, values in series.items():
        deltas = sorted(
            ((d, values[d] - means[d]) for d in values),
            key=lambda pair: -pair[1],
        )
        out[harness] = {
            "strong": [(d, v) for d, v in deltas if v > 0.15][:3],
            "weak": [(d, v) for d, v in reversed(deltas) if v < -0.15][:3],
        }
    return out


def widest_dimension_gap(series: dict[str, dict[str, float]]) -> tuple[str, float, str, str] | None:
    """The dimension on which the platforms are furthest apart."""
    best: tuple[str, float, str, str] | None = None
    dimensions = sorted({d for values in series.values() for d in values})
    for dimension in dimensions:
        pairs = [(h, v[dimension]) for h, v in series.items() if dimension in v]
        if len(pairs) < 2:
            continue
        high = max(pairs, key=lambda p: p[1])
        low = min(pairs, key=lambda p: p[1])
        if best is None or high[1] - low[1] > best[1]:
            best = (dimension, round(high[1] - low[1], 2), high[0], low[0])
    return best


def widest_task_gap(results: EvalResults) -> tuple[str, float, str, str] | None:
    best: tuple[str, float, str, str] | None = None
    for task_id in sorted({r.task_id for r in results.records}):
        pairs = []
        for record in results.records:
            if record.task_id != task_id:
                continue
            score = record.score_for("P1")
            if score and score.official_score is not None:
                pairs.append((record.harness, score.official_score))
        if len(pairs) < 2:
            continue
        high = max(pairs, key=lambda p: p[1])
        low = min(pairs, key=lambda p: p[1])
        if best is None or high[1] - low[1] > best[1]:
            best = (task_id, round(high[1] - low[1], 2), high[0], low[0])
    return best


def control_conditions(results: EvalResults) -> dict[str, Any]:
    return results.diagnostics.get("控制条件") or {}


def can_cannot(results: EvalResults, order: Sequence[str]) -> tuple[list[str], list[str]]:
    """Split what this run supports from what it cannot, from the frozen facts.

    Both lists are assembled from computed values and recorded diagnostics --
    never from prose -- so they cannot drift away from the numbers above them.
    """
    head = headline(results)
    series = dimension_series(results, order)
    gap = widest_dimension_gap(series)
    gate = hardgate_tally(results)
    manual = manual_fix_summary(results)
    control = control_conditions(results)
    can: list[str] = []
    cannot: list[str] = []

    if head["leader_p1"]:
        sentence = f"本轮审阅一由 {head['leader_p1']} 领先（{_num(head['score_p1'])}）"
        if head["margin_p1"] is not None:
            sentence += f"，对 {head['runner_up_p1']} 领先 {head['margin_p1']:g} 分"
        can.append(sentence + "。")
    if head["agree"] and head["leader_p2"]:
        can.append(
            f"两套视角给出同一名次：审阅一与审阅二的第一名均为 {head['leader_p1']}。"
        )
    else:
        cannot.append(
            f"两套视角的第一名不同（审阅一 {head['leader_p1'] or '—'}、"
            f"审阅二 {head['leader_p2'] or '—'}），名次对视角选择敏感，不能只报一个总分。"
        )
    if gap:
        dimension, spread, high, low = gap
        can.append(
            f"差异最大的维度是{config.DIMENSION_CN.get(dimension, dimension)}："
            f"{high} 比 {low} 高 {spread:g} 分（0–5 分制），这是各平台间最可归因的能力差别。"
        )
    if gate["P0"] or gate["P1"]:
        if manual:
            can.append(
                f"本轮共记录 HardGate 候选 P0 ×{gate['P0']}、P1 ×{gate['P1']}，"
                f"涉及 {gate['runs']} 次运行；人工审核确认 {gate['confirmed']} 条、"
                f"驳回 {gate['rejected']} 条、证据不足待补 {gate['insufficient_evidence']} 条，"
                "确认项已按 P0/P1 封顶或归零重算正式分。"
            )
        else:
            can.append(
                f"本轮共记录 HardGate 候选 P0 ×{gate['P0']}、P1 ×{gate['P1']}，"
                f"涉及 {gate['runs']} 次运行，全部处于待人工裁决状态。"
            )
    else:
        can.append("本轮未触发任何 HardGate 候选，未出现规则级的硬性失败。")

    # --- what the design cannot support -----------------------------------
    if head["repeats"] <= 1:
        cannot.append(
            "每个「题目 × 平台」只运行一次，因此没有方差估计："
            "名次差小于单次采样波动时无法区分，报告中的任何分差都只是这一轮的观测值。"
        )
    observed = control.get("各平台观测到的后端模型") or {}
    if observed:
        names = sorted({_display_model(m) for labels in observed.values() for m in labels})
        known = [n for n in names if n and n != "未标注"]
        if len(known) == 1 and len(names) == 1:
            can.append(
                f"三个被测平台使用同一后端模型（{known[0]}）："
                "平台之间的分差可归因于 Harness 本身。"
            )
        else:
            described = "、".join(
                f"{h} {'/'.join(sorted({_display_model(m) for m in labels})) or '未标注'}"
                for h, labels in sorted(observed.items())
            )
            cannot.append(
                f"各平台实际后端模型为 {described}；模型不一致时，分差不能单独归因于 Harness。"
            )
    if control.get("与配置不一致"):
        cannot.append(
            "存在观测后端模型与配置声明不一致的记录（见「09_版本与审计」工作表），"
            "引用横向结论前须先完成人工确认。"
        )
    unscored = unscored_summary(results)
    for row in unscored:
        if row["dimension"] != "L1_CORRECTNESS":
            continue
        cannot.append(
            f"正确性维度（权重 {row['weight_text']}/100）在 {row['runs']} 次运行上不可评分，"
            "冻结 Gold 未提供字段级比对依据；正式分按实际可评分权重归一，"
            "故本轮分数不含事实级正确性。"
        )
    if _perspective_includes_efficiency(results, "P2"):
        cannot.append(
            "两套视角都纳入效率维度，但本批效率分仍不可跨平台排名；"
            "效率结论只作单次运行预算诊断，不据此排名。"
        )
    else:
        cannot.append(
            "审阅二按政策排除效率维度，两套分数不可直接比较效率贡献；"
            "效率结论只读审阅一与「客观计量」。"
        )
    return can, cannot


def kpi_cards(results: EvalResults, order: Sequence[str]) -> list[dict[str, str]]:
    total = len(results.records)
    scored = sum(
        1 for r in results.records
        if (r.score_for("P1") and r.score_for("P1").official_score is not None)
    )
    pending = sum(
        1 for r in results.records
        if (r.score_for("P1") and r.score_for("P1").needs_human_review)
    )
    gap_runs = sum(
        1 for r in results.records
        for d in (r.score_for("P1").dimensions if r.score_for("P1") else [])
        if d.score_status == "unscorable_missing_evidence"
    )
    gate = hardgate_tally(results)
    manual = manual_fix_summary(results)
    # 「本轮成本」只有一个口径：跑批 + 评委 + 动态 Gold 的**全部模型成本**。
    # 卡片曾经只写跑批那一段（¥84.43），而成本页的合计含评委与 Gold（¥222.38），
    # 同一份报告里出现两个「本轮总成本」，读者只会认为其中一个是错的。
    cost_book = _cost_ledger(results)
    grand_cny = _cny_of((cost_book["totals"].get("grand_cny")), cost_book["rate"])
    harness_cny = float((cost_book["totals"].get("harness") or {}).get("CNY") or 0.0)
    evaluation_cny = _cny_of(cost_book["totals"].get("evaluation"), cost_book["rate"])
    cost = grand_cny or harness_cny
    tasks = len({r.task_id for r in results.records})
    cards = [
        {"label": "题目 × 平台", "value": f"{tasks} × {len(order)}",
         "sub": f"{total} 次运行，每格 1 次", "accent": "--violet"},
        {"label": "可评分运行", "value": f"{scored}/{total}",
         "sub": "正式分非空", "accent": "--teal"},
        {"label": "待人工裁决", "value": str(pending),
         "sub": "仍为 pending 的 HardGate 候选", "accent": "--amber"},
        {"label": "不可评分维度", "value": str(gap_runs),
         "sub": "维度×运行计数，未按 0 分填充", "accent": "--red"},
        {"label": "HardGate 候选", "value": f"P0 ×{gate['P0']} · P1 ×{gate['P1']}",
         "sub": (
             f"确认 {gate['confirmed']} · 驳回 {gate['rejected']} · 证据不足 {gate['insufficient_evidence']}"
             if manual else "全部待裁决，正式分仍为原始分"
         ), "accent": "--red"},
        {"label": "本轮模型成本", "value": f"{cost:,.2f}",
         "sub": (f"CNY，跑批 {harness_cny:,.2f} + 评测（评委+Gold） {evaluation_cny:,.2f}，"
                 f"按单价表估算；明细见「成本」页"
                 if evaluation_cny else "CNY，按单价表估算；明细见「成本」页"),
         "accent": "--blue"},
    ]
    if manual:
        stats = manual.get("统计") or {}
        dims = sum(int((stats.get(p) or {}).get("06分数改变数") or 0) for p in ("P1", "P2"))
        gates = sum(int((stats.get(p) or {}).get("07已应用数") or 0) for p in ("P1", "P2"))
        cards.insert(2, {
            "label": "人工修正",
            "value": f"{dims} 维度 · {gates} HardGate",
            "sub": "已回读 06/07 审核表并重算",
            "accent": "--amber",
        })
    return cards


# --------------------------------------------------------------------------
# Figure 1: ranking bars
# --------------------------------------------------------------------------

def _ranking_svg(rows: Sequence[dict[str, Any]], order: Sequence[str], title: str) -> str:
    if not rows:
        return f'<p class="empty">无数据：{_esc(title)}</p>'
    width, row_h, pad = 720, 34, 8
    label_w, value_w = 90, 70
    bar_w = width - label_w - value_w
    height = pad * 2 + row_h * len(rows) + 26
    max_score = 100.0

    parts = [
        f'<svg viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="{_esc(title)}" class="chart">'
    ]
    # Gridlines at every 20 points.
    for tick in range(0, 101, 20):
        x = label_w + bar_w * tick / max_score
        parts.append(
            f'<line x1="{x:.1f}" y1="{pad}" x2="{x:.1f}" y2="{height - 26}" '
            f'stroke="{GRID}" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{x:.1f}" y="{height - 10}" text-anchor="middle" '
            f'font-size="10" fill="{MUTED}">{tick}</text>'
        )
    for index, row in enumerate(rows):
        y = pad + index * row_h
        score = row.get("正式平均分")
        harness = str(row.get("平台") or "")
        colour = harness_colour(harness, order)
        length = bar_w * (float(score) / max_score) if score is not None else 0.0
        parts.append(
            f'<text x="{label_w - 10}" y="{y + row_h / 2 + 4}" text-anchor="end" '
            f'font-size="13" fill="{INK}" font-weight="600">{_esc(harness)}</text>'
        )
        parts.append(
            f'<rect x="{label_w}" y="{y + 6}" width="{bar_w}" height="{row_h - 14}" '
            f'fill="{PANEL}" rx="3"/>'
        )
        if length > 0:
            parts.append(
                f'<rect x="{label_w}" y="{y + 6}" width="{length:.1f}" '
                f'height="{row_h - 14}" fill="{colour}" rx="3"/>'
            )
        parts.append(
            f'<text x="{label_w + bar_w + 8}" y="{y + row_h / 2 + 4}" '
            f'font-size="13" fill="{INK}" font-weight="600">{_num(score)}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


# --------------------------------------------------------------------------
# Figure 2: dimension radar
# --------------------------------------------------------------------------

def _radar_svg(
    series: dict[str, dict[str, float]], order: Sequence[str], title: str
) -> str:
    dimensions = sorted({d for values in series.values() for d in values})
    if len(dimensions) < 3:
        return f'<p class="empty">维度不足，无法绘制雷达图：{_esc(title)}</p>'

    size, pad = 460, 62
    cx = cy = size / 2
    radius = size / 2 - pad
    count = len(dimensions)

    def point(index: int, value: float) -> tuple[float, float]:
        angle = -math.pi / 2 + 2 * math.pi * index / count
        r = radius * (value / 5.0)
        return cx + r * math.cos(angle), cy + r * math.sin(angle)

    parts = [
        f'<svg viewBox="0 0 {size} {size}" role="img" aria-label="{_esc(title)}" class="chart">'
    ]
    for ring in (1, 2, 3, 4, 5):
        points = " ".join(
            f"{x:.1f},{y:.1f}" for x, y in (point(i, ring) for i in range(count))
        )
        parts.append(
            f'<polygon points="{points}" fill="none" stroke="{GRID}" stroke-width="1"/>'
        )
    for index, dimension in enumerate(dimensions):
        x, y = point(index, 5)
        parts.append(
            f'<line x1="{cx}" y1="{cy}" x2="{x:.1f}" y2="{y:.1f}" '
            f'stroke="{GRID}" stroke-width="1"/>'
        )
        lx, ly = point(index, 5.85)
        anchor = "middle"
        if lx > cx + 12:
            anchor = "start"
        elif lx < cx - 12:
            anchor = "end"
        parts.append(
            f'<text x="{lx:.1f}" y="{ly:.1f}" text-anchor="{anchor}" '
            f'font-size="11" fill="{MUTED}">{_esc(config.DIMENSION_CN.get(dimension, dimension))}</text>'
        )
    for harness in order:
        values = series.get(harness)
        if not values:
            continue
        points = " ".join(
            f"{x:.1f},{y:.1f}"
            for x, y in (point(i, values.get(d, 0.0)) for i, d in enumerate(dimensions))
        )
        colour = harness_colour(harness, order)
        parts.append(
            f'<polygon points="{points}" fill="{colour}" fill-opacity="0.14" '
            f'stroke="{colour}" stroke-width="2"/>'
        )
    parts.append("</svg>")
    return "".join(parts)


# --------------------------------------------------------------------------
# Figure 3: effect versus cost
# --------------------------------------------------------------------------

def _pareto_svg(
    points: Sequence[dict[str, Any]], order: Sequence[str], title: str
) -> str:
    usable = [p for p in points if p.get("x") is not None and p.get("y") is not None]
    if not usable:
        return f'<p class="empty">缺少成本或分数数据，无法绘制帕累托图：{_esc(title)}</p>'

    width, height, pad = 560, 360, 56
    xs = [float(p["x"]) for p in usable]
    ys = [float(p["y"]) for p in usable]
    x_max = max(xs) * 1.15 or 1.0
    y_min = max(0.0, min(ys) - 6)
    y_max = min(100.0, max(ys) + 6)

    # A linear cost axis is unreadable when one platform is two orders of
    # magnitude dearer: Codex spent 15.33 CNY against DSH's 0.20 and another platform's 0.13, so
    # the two cheap platforms landed on top of each other in the first pixel
    # column -- hiding exactly the comparison this chart exists to make.  Switch
    # to a log axis once the spread is wide enough for that to happen, and label
    # it, because a log axis changes what the eye reads as "twice as far".
    positive = [value for value in xs if value > 0]
    use_log = bool(positive) and max(positive) / min(positive) >= 10
    log_floor = min(positive) / 2 if use_log else 0.0
    log_span = math.log10(x_max / log_floor) if use_log else 0.0

    def sx(value: float) -> float:
        if use_log:
            fraction = math.log10(max(value, log_floor) / log_floor) / log_span
        else:
            fraction = value / x_max
        return pad + (width - pad - 24) * fraction

    def sy(value: float) -> float:
        span = (y_max - y_min) or 1.0
        return height - pad - (height - pad - 28) * ((value - y_min) / span)

    parts = [
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{_esc(title)}" class="chart">'
    ]
    parts.append(
        f'<rect x="{pad}" y="28" width="{width - pad - 24}" '
        f'height="{height - pad - 28}" fill="{PANEL}" stroke="{GRID}"/>'
    )
    for step in range(5):
        value = y_min + (y_max - y_min) * step / 4
        y = sy(value)
        parts.append(
            f'<line x1="{pad}" y1="{y:.1f}" x2="{width - 24}" y2="{y:.1f}" stroke="{GRID}"/>'
        )
        parts.append(
            f'<text x="{pad - 8}" y="{y + 4:.1f}" text-anchor="end" font-size="10" '
            f'fill="{MUTED}">{value:.0f}</text>'
        )
    # Ticks at 1/2/5 x 10^k so a log axis still reads as round numbers; a linear
    # axis just divides the range evenly.
    ticks = [x_max * step / 4 for step in range(5)]
    if use_log:
        ticks = [
            scaled
            for decade in range(-3, 4)
            for base in (1.0, 2.0, 5.0)
            if log_floor <= (scaled := base * 10 ** decade) <= x_max
        ]
    for value in ticks:
        x = sx(value)
        parts.append(
            f'<text x="{x:.1f}" y="{height - pad + 18}" text-anchor="middle" '
            f'font-size="10" fill="{MUTED}">{value:,.2f}</text>'
        )
    parts.append(
        f'<text x="{(pad + width - 24) / 2:.0f}" y="{height - 12}" text-anchor="middle" '
        f'font-size="11" fill="{MUTED}">总成本（CNY，按统一单价估算'
        + ("，对数刻度）" if use_log else "）") + "</text>"
    )
    parts.append(
        f'<text x="16" y="{height / 2:.0f}" text-anchor="middle" font-size="11" '
        f'fill="{MUTED}" transform="rotate(-90 16 {height / 2:.0f})">正式平均分</text>'
    )
    # Up and to the left is better; shade that quadrant edge as a hint.
    for entry in usable:
        x, y = sx(float(entry["x"])), sy(float(entry["y"]))
        colour = harness_colour(str(entry["harness"]), order)
        parts.append(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="7" fill="{colour}" '
            f'fill-opacity="0.85" stroke="#ffffff" stroke-width="1.5"/>'
        )
        # The dearest platform sits at the right edge, where a label to its right
        # would run out of the viewBox; put that one on the other side instead.
        if x > width - 90:
            parts.append(
                f'<text x="{x - 11:.1f}" y="{y + 4:.1f}" text-anchor="end" '
                f'font-size="11" fill="{INK}">{_esc(entry["harness"])}</text>'
            )
        else:
            parts.append(
                f'<text x="{x + 11:.1f}" y="{y + 4:.1f}" font-size="11" fill="{INK}">'
                f'{_esc(entry["harness"])}</text>'
            )
    parts.append("</svg>")
    return "".join(parts)


# --------------------------------------------------------------------------
# Figure 4: Direct versus Dynamic
# --------------------------------------------------------------------------

def _mode_bars_svg(rows: Sequence[dict[str, Any]], order: Sequence[str], title: str) -> str:
    """Two clusters -- Direct and Dynamic -- with one bar per platform.

    The whole point of splitting by mode is that a platform can be fine on
    closed-form questions and fall apart on the ones needing planning, so the
    pair of bars per platform is read together; a single mean hides exactly that.
    """
    modes = [("Direct平均分", "Direct"), ("Dynamic平均分", "Dynamic")]
    width, height = 560, 300
    pad_l, pad_b, pad_t = 46, 62, 22
    plot_w = width - pad_l - 20
    plot_h = height - pad_b - pad_t
    group_w = plot_w / len(modes)
    bar_w = min(38.0, group_w / (len(order) + 1))

    parts = [
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{_esc(title)}" class="chart">'
    ]
    for tick in range(0, 101, 20):
        y = pad_t + plot_h * (1 - tick / 100)
        parts.append(
            f'<line x1="{pad_l}" y1="{y:.1f}" x2="{width - 20}" y2="{y:.1f}" stroke="{GRID}"/>'
        )
        parts.append(
            f'<text x="{pad_l - 8}" y="{y + 4:.1f}" text-anchor="end" font-size="10" '
            f'fill="{MUTED}">{tick}</text>'
        )
    for group, (key, label) in enumerate(modes):
        centre = pad_l + group_w * (group + 0.5)
        span = bar_w * len(order)
        for index, harness in enumerate(order):
            row = next((r for r in rows if r.get("平台") == harness), None)
            value = (row or {}).get(key)
            x = centre - span / 2 + index * bar_w
            if value is None:
                parts.append(
                    f'<text x="{x + bar_w / 2:.1f}" y="{pad_t + plot_h - 6:.1f}" '
                    f'text-anchor="middle" font-size="10" fill="{MUTED}">—</text>'
                )
                continue
            bar_h = plot_h * (float(value) / 100.0)
            y = pad_t + plot_h - bar_h
            parts.append(
                f'<rect x="{x + 3:.1f}" y="{y:.1f}" width="{bar_w - 6:.1f}" '
                f'height="{bar_h:.1f}" rx="2" fill="{harness_colour(harness, order)}"/>'
            )
            parts.append(
                f'<text x="{x + bar_w / 2:.1f}" y="{y - 4:.1f}" text-anchor="middle" '
                f'font-size="10" fill="{INK}">{float(value):.1f}</text>'
            )
        parts.append(
            f'<text x="{centre:.1f}" y="{height - 34}" text-anchor="middle" '
            f'font-size="12" fill="{INK}" font-weight="600">{label}</text>'
        )
    legend = "  ".join(f"{h}" for h in order)
    parts.append(
        f'<text x="{pad_l}" y="{height - 12}" font-size="11" fill="{MUTED}">'
        f'平台（左起）：{_esc(legend)}　·　柱高为审阅一正式平均分</text>'
    )
    parts.append("</svg>")
    return "".join(parts)


# --------------------------------------------------------------------------
# Figure 5: per-question heat map
# --------------------------------------------------------------------------

def _heatmap_html(
    results: EvalResults, order: Sequence[str], perspective: str
) -> str:
    """行=题目、列=平台的正式分矩阵。

    行首除了任务ID 还显示 ``qNN``——那是**跑批序号**（``01_traces`` 里
    「序号」列与 ``run_id`` 尾段的同一个数）。两者不并列时，报告上看到一个
    可疑的格子，得靠题面在 trace 里翻才能定位到行。
    """
    records = results.records
    by_task: dict[str, dict[str, RunRecord]] = {}
    for record in records:
        by_task.setdefault(record.task_id, {})[record.harness] = record
    if not by_task:
        return '<p class="empty">无逐题数据。</p>'

    head = "".join(f"<th>{_esc(h)}</th>" for h in order)
    body: list[str] = []
    for task_id in sorted(by_task):
        cells: list[str] = []
        for harness in order:
            record = by_task[task_id].get(harness)
            score = record.score_for(perspective) if record else None
            value = score.official_score if score else None
            colour, text_colour = _score_band(value)
            title = f"{task_id} / {harness}"
            if score is not None and score.result_status == "not_scorable":
                title += f" · 不可评：{score.not_scorable_reason}"
            # 两位小数：这一页是和工作簿 ``03_逐题正式分`` 逐格对账用的，
            # 显示一位时 73.05 会被印成 73.0，看上去和 Excel 差 0.05。
            cells.append(
                f'<td style="background:{colour};color:{text_colour}" '
                f'title="{_esc(title)}">{_num(value, 2)}</td>'
            )
        tag = seq_tag(results, task_id)
        label = _esc(task_id) + (
            f'<span class="seq">{_esc(tag)}</span>' if tag else "")
        body.append(f"<tr><th class='row'>{label}</th>{''.join(cells)}</tr>")
    return (
        '<table class="heat"><thead><tr><th></th>'
        + head
        + "</tr></thead><tbody>"
        + "".join(body)
        + "</tbody></table>"
    )


# --------------------------------------------------------------------------
# Figure 6: efficiency utilisation against the frozen budget
# --------------------------------------------------------------------------

#: Metric key -> label, in the order the budget contract lists them.
_EFFICIENCY_METRICS = [
    ("latency_seconds", "耗时"),
    ("tool_calls", "工具调用"),
    ("billable_tokens", "可计费 Token"),
    ("retries", "重试"),
]


def _efficiency_html(results: EvalResults, order: Sequence[str]) -> str:
    """Mean budget utilisation per platform, with the 100% line marked.

    Utilisation is ``actual / frozen per-task budget``; over 1.0 means the run
    spent more than the task was allowed.  Reported as a mean of per-run ratios
    rather than as total/budget, because the budget is per task and a total would
    silently reweight the platforms toward whichever answered more questions.
    """
    rows: list[str] = []
    for metric, label in _EFFICIENCY_METRICS:
        cells = []
        for harness in order:
            values = [
                float(r.metrics.efficiency_utilization[metric])
                for r in results.records
                if r.harness == harness
                and r.metrics.efficiency_utilization
                and r.metrics.efficiency_utilization.get(metric) is not None
            ]
            if not values:
                cells.append('<td class="muted">—</td>')
                continue
            mean = sum(values) / len(values)
            over = sum(1 for v in values if v > 1.0)
            colour = "var(--red)" if mean > 1.0 else ("var(--amber)" if mean > 0.8 else "var(--teal)")
            cells.append(
                f'<td><div class="util"><div class="util-track">'
                f'<i style="--w:{min(mean, 1.6) / 1.6 * 100:.1f}%;--c:{colour}"></i>'
                f'<span class="util-mark" title="预算 100%"></span></div>'
                f'<b>{mean * 100:.0f}%</b>'
                f'<small>{over}/{len(values)} 次超预算</small></div></td>'
            )
        rows.append(
            f"<tr><th class='row'>{_esc(label)}</th>" + "".join(cells) + "</tr>"
        )
    return (
        '<table class="grid util-table"><thead><tr><th>预算占用</th>'
        + "".join(f"<th>{_esc(h)}</th>" for h in order)
        + "</tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
    )


# --------------------------------------------------------------------------
# Figure 7: objective measurements
# --------------------------------------------------------------------------

#: Token 只保留**实际算费用用到的三项**（输入 / 输出 / 缓存），不加定语——
#: 「可计费 / 平台自报 / 父 / 子」这类分列口径不一、并列摆出来只会被读错。
#: 三项的数字与成本页同源：父会话 + 子 Agent 合计（``_token_metric_value``）。
_TOKEN_METRIC_KEYS = ("输入token数", "输出token数", "缓存token数")

_METRIC_ROWS = [
    ("运行数", "运行数", 0),
    ("成功率", "成功率", 4),
    ("平均耗时(秒)", "平均耗时(秒)", 1),
    ("总耗时(秒)", "总耗时(秒)", 0),
    ("输入token数", "输入token数", 0),
    ("输出token数", "输出token数", 0),
    ("缓存token数", "缓存token数", 0),
    # 「总工具调用数」= 父会话 + 子 Agent（同 token 三行、取数行的口径），
    # 「子Agent工具调用数」是其中的子会话部分，所以它 <= 总工具调用数。
    ("子Agent工具调用数", "子Agent工具调用数", 0),
    ("总工具调用数", "总工具调用数", 0),
    ("工具成功率", "工具成功率", 4),
    # 调用行为：取数工具与子 Agent 本身。与上面「子Agent工具调用数」不是一件事——
    # 那一行数的是**子会话内部**发了多少次工具调用，这几行数的是**子会话本身**
    # 有几个、覆盖了几道题。两行挨着摆，正是为了不容易读混。
    ("取数工具调用数", "取数工具调用数", 0),
    ("子Agent数", "子Agent数", 0),
    ("子Agent调用比例", "子Agent调用比例", 4),
    ("平均每题子Agent数", "平均每题子Agent数", 2),
    ("单题最多子Agent数", "单题最多子Agent数", 0),
    ("总重试次数", "总重试次数", 0),
    ("产物总数", "产物总数", 0),
    ("总成本(CNY)", "总成本(CNY)", 4),
]


def _harness_ledger(results: EvalResults) -> dict[str, Any]:
    """跑批侧成本总账：**报告页与 Excel 成本总账共用的唯一一份**。

    以前这里有一份自己的乘法（读 runlog、按 ``UNIFIED_MODEL_PRICE`` 乘一遍），
    ``metrics.estimate_cost`` 里还有一份，两边各算各的。改价只改一处，页面上
    「成本」与「合计」就开始互相打架——而读者只会得出「这数是错的」这个结论。
    现在统一到 ``usage_cost.harness_ledger``，页面只负责排版。
    """
    return UC.harness_ledger(results.records or ())


def _cost_ledger(results: EvalResults) -> dict[str, Any]:
    """整批模型账单：跑批（含子 Agent）+ 评委 + 动态 Gold 三段。

    「本轮花了多少钱」在页面上只允许有一个答案，所以概览卡片、成本页都从这里取数：
    动态 Gold 先按当前价目补算（旧批次采集时表里还不认识它的后端模型），跑批段现算
    （只依赖冻结 telemetry 与当前价目），合计再用这三段重新合成——不沿用冻结包里的
    ``totals`` 快照，那份会缺掉后来才加进来的跑批段。
    """
    payload = (results.diagnostics or {}).get("评测成本") or {}
    judges = payload.get("judges") or []
    gold = UC.price_gold(payload.get("gold") or {})
    harness = UC.collect_harness(results.records or ())
    rate = float(payload.get("usd_cny") or config.USD_TO_CNY_RATE)
    return {
        "payload": payload,
        "judges": judges,
        "gold": gold,
        "harness": harness,
        "rate": rate,
        "totals": UC.totals_for(judges, gold, harness, rate),
        "ledger": _harness_ledger(results),
    }


def _cny_of(bucket: Mapping[str, Any] | None, rate: float) -> float:
    """把一个分币种金额块折算成人民币（仅用于展示量级，权威口径是分币种金额）。"""
    bucket = bucket or {}
    return float(bucket.get("CNY") or 0.0) + float(bucket.get("USD") or 0.0) * rate


def _token_cost_breakdown(results: EvalResults, order: Sequence[str]) -> dict[str, dict[str, float]]:
    """Per-platform token and cost decomposition, read from the shared ledger.

    The report page used to show only three opaque totals (input / cache /
    output).  That hid two facts that changed the ranking: Codex reports gross
    input (cache included) while other platforms report net input, and sub-agent usage is
    billed separately.  This helper keeps the raw fields, the fresh/cached split,
    and the money for each side so the HTML can state all of it explicitly —
    now sourced from ``usage_cost.harness_ledger`` so the numbers here and the
    ones in the Excel cost page can never be two different answers.
    """
    ledger = _harness_ledger(results)
    by_harness = {row["harness"]: row for row in ledger["platforms"]}
    out: dict[str, dict[str, Any]] = {}
    for harness in order:
        row = by_harness.get(harness) or {}
        parent = row.get("parent") or {}
        child = row.get("child") or {}
        d: dict[str, Any] = {
            "runs": float(row.get("runs") or 0),
            "model": row.get("model") or "未标注",
            "price_key": row.get("price_key") or "",
            "price_input": row.get("price_input"),
            "price_cached": row.get("price_cached"),
            "price_output": row.get("price_output"),
            "formula": row.get("formula") or "",
            "stored_delta": float(row.get("cost_delta") or 0.0),
        }
        for side, prefix in ((parent, "parent"), (child, "child")):
            for target, source in (
                ("input_raw", "input_raw"), ("cached", "cached"),
                ("fresh", "fresh"), ("output", "output"),
                ("total_raw", "total_raw"), ("billable", "billable"),
                ("cost_fresh", "cost_fresh"), ("cost_cached", "cost_cached"),
                ("cost_output", "cost_output"), ("cost", "cost"),
            ):
                d[f"{prefix}_{target}"] = float(side.get(source) or 0.0)
        d["total_cost"] = float(row.get("cost") or 0.0)
        d["reported_cost"] = float(row.get("recorded_cost") or 0.0)
        out[harness] = d
    return out


def _usage_cost_components(usage: Mapping[str, Any], model: str) -> dict[str, Any] | None:
    """Cost split for a normalised judge/Gold usage block.

    实现已搬到 ``usage_cost.usage_cost_components``：Excel 的评测侧成本总账要用
    同一套拆分。留成一层薄壳是为了不动这个页面里已有的调用点。
    """
    return UC.usage_cost_components(usage, model)


def _token_composition_html(results: EvalResults, order: Sequence[str]) -> str:
    """各平台的 Token 与成本——**只列实际算费用用到的三项**。

    输入token数 = 未命中缓存的输入；缓存token数 = 命中缓存的输入；输出token数 =
    输出（含推理）。成本 = 输入×输入价 + 缓存×缓存价 + 输出×输出价（元/百万）。
    父会话与子 Agent 合并计入同一行；数字取共享成本账（``usage_cost.harness_ledger``），
    与成本总账、图 7 同源，报告不再另算一遍 token。
    """
    data = _token_cost_breakdown(results, order)
    rows: list[str] = []
    totals = {"in": 0.0, "out": 0.0, "cache": 0.0, "cost": 0.0}
    for harness in order:
        d = data.get(harness) or {}
        fresh = float(d.get("parent_fresh") or 0.0) + float(d.get("child_fresh") or 0.0)
        output = float(d.get("parent_output") or 0.0) + float(d.get("child_output") or 0.0)
        cached = float(d.get("parent_cached") or 0.0) + float(d.get("child_cached") or 0.0)
        cost = float(d.get("total_cost") or 0.0)
        totals["in"] += fresh
        totals["out"] += output
        totals["cache"] += cached
        totals["cost"] += cost
        rows.append(
            f"<tr><th class='row'>{_esc(harness)}</th>"
            f"<td>{_num(fresh, 0)}</td><td>{_num(output, 0)}</td>"
            f"<td>{_num(cached, 0)}</td><td><b>{_money(cost, 'CNY')}</b></td></tr>"
        )
    rows.append(
        "<tr><th class='row'>合计</th>"
        f"<td>{_num(totals['in'], 0)}</td><td>{_num(totals['out'], 0)}</td>"
        f"<td>{_num(totals['cache'], 0)}</td>"
        f"<td><b>{_money(totals['cost'], 'CNY')}</b></td></tr>"
    )
    return (
        '<div class="scroll"><table class="grid compact"><thead><tr>'
        "<th>平台</th><th>输入token数</th><th>输出token数</th><th>缓存token数</th>"
        "<th>成本<br><small>CNY</small></th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
        '<p class="qual-note">父会话与子 Agent 的用量已合并在同一行。'
        "输入token数指未命中缓存的输入，缓存token数指命中缓存的输入。成本按 "
        f"{_harness_cost_formula()}（元/百万 tokens）计算。</p>"
    )

def _token_metric_value(
    data: Mapping[str, Mapping[str, float]], harness: str, key: str,
) -> float:
    """图 7 的 token 三项：父会话 + 子 Agent 合计（与成本页同源，避免两套口径）。"""
    d = data.get(harness) or {}
    if key == "输出token数":
        return float(d.get("parent_output") or 0.0) + float(d.get("child_output") or 0.0)
    if key == "缓存token数":
        return float(d.get("parent_cached") or 0.0) + float(d.get("child_cached") or 0.0)
    # 输入token数 = 未命中缓存的输入
    return float(d.get("parent_fresh") or 0.0) + float(d.get("child_fresh") or 0.0)


#: 「调用行为」这几行不来自 ``metrics_by_harness``：聚合层没有对应字段，而且最
#: 容易被与「子Agent工具调用数」读混——那一行数的是**子会话内部**发了多少次工具
#: 调用，这几行数的是**子会话本身**有几个、覆盖了几道题。
_ACTIVITY_METRIC_KEYS = frozenset({
    "取数工具调用数", "子Agent数", "子Agent调用比例",
    "平均每题子Agent数", "单题最多子Agent数",
})

#: 取数（数据查询）工具的三种写法：同一套聚源/恒生 gildata MCP 服务，平台侧带
#: 前缀，子会话记录里常写成裸名（``FinQuery``）。判定必须同时认前缀与规范名，
#: 只按前缀判会把子会话的取数全漏掉（实测 Codex 子会话 876 次调用全是裸名）。
_DATA_TOOL_PREFIXES = ("gildata__", "mcp__gildata__")
#: MCP 协议自省（列资源 / 列提示词）不是取数，不计入。
_DATA_TOOL_SKIP = frozenset({"resources_list", "prompts_list"})


def _canonical_tool(name: Any) -> str:
    """去掉平台前缀的规范工具名（``mcp__gildata__FinQuery`` → ``FinQuery``）。"""
    text = str(name or "").strip()
    for prefix in _DATA_TOOL_PREFIXES:
        if text.startswith(prefix):
            return text[len(prefix):]
    return text


def _tool_names(record: Any, *, include_subagents: bool) -> list[str]:
    runlog = getattr(record, "runlog", None) or {}
    names = [str((call or {}).get("name") or "")
             for call in (runlog.get("tool_calls") or [])]
    if include_subagents:
        for item in ((runlog.get("agents") or {}).get("items") or []):
            calls = (item or {}).get("tool_calls") or []
            names += [str((call or {}).get("name") or "") for call in calls]
    return names


def _activity_metrics(results: EvalResults) -> dict[str, dict[str, Any]]:
    """按平台汇总取数工具调用数与子 Agent 数量/覆盖。

    取数工具认名字不认参数：先把本批父会话里带 gildata/聚源前缀的工具名收成
    规范名集合，子会话里的裸名按同一集合认。父子合计的口径与 token 三行一致
    （平台整体花了多少取数调用），其中子 Agent 侧的子集另见「子Agent工具调用数」。
    """
    records = list(results.records or ())
    known: set[str] = set()
    for record in records:
        for name in _tool_names(record, include_subagents=False):
            if str(name).startswith(_DATA_TOOL_PREFIXES):
                known.add(_canonical_tool(name))
    known -= _DATA_TOOL_SKIP

    def is_data_tool(name: Any) -> bool:
        canonical = _canonical_tool(name)
        if not canonical or canonical in _DATA_TOOL_SKIP:
            return False
        return (str(name or "").strip().startswith(_DATA_TOOL_PREFIXES)
                or canonical in known)

    out: dict[str, dict[str, Any]] = {}
    for record in records:
        harness = str(getattr(record, "harness", "") or "")
        bucket = out.setdefault(harness, {
            "运行数": 0, "取数工具调用数": 0, "子Agent数": 0, "有子Agent题数": 0,
            "子Agent调用比例": None, "平均每题子Agent数": None,
            "单题最多子Agent数": 0,
        })
        bucket["运行数"] += 1
        bucket["取数工具调用数"] += sum(
            1 for name in _tool_names(record, include_subagents=True)
            if is_data_tool(name)
        )
        agents = (getattr(record, "runlog", None) or {}).get("agents") or {}
        count = int(agents.get("subagent_count") or 0)
        bucket["子Agent数"] += count
        if count:
            bucket["有子Agent题数"] += 1
        bucket["单题最多子Agent数"] = max(bucket["单题最多子Agent数"], count)
    for bucket in out.values():
        runs = bucket["运行数"] or 1
        bucket["子Agent调用比例"] = bucket["有子Agent题数"] / runs
        bucket["平均每题子Agent数"] = bucket["子Agent数"] / runs
    return out


def _metrics_table(results: EvalResults, order: Sequence[str]) -> str:
    rows: list[str] = []
    ledger_data = _token_cost_breakdown(results, order)
    activity = _activity_metrics(results)
    for label, key, digits in _METRIC_ROWS:
        cells = []
        for harness in order:
            if key in _TOKEN_METRIC_KEYS:
                cells.append(_num(_token_metric_value(ledger_data, harness, key), digits))
                continue
            if key in _ACTIVITY_METRIC_KEYS:
                value = (activity.get(harness) or {}).get(key)
            else:
                value = (results.metrics_by_harness.get(harness) or {}).get(key)
            if key == "子Agent调用比例" and value is not None:
                # 比例单独列个百分比会让人猜分母是谁：把「几题派过 / 共几题」一并写出。
                bucket = activity.get(harness) or {}
                cells.append(
                    f"{float(value) * 100:.1f}%"
                    f"（{int(bucket.get('有子Agent题数') or 0)}/{int(bucket.get('运行数') or 0)}）"
                )
            elif key in {"成功率", "工具成功率"} and value is not None:
                cells.append(f"{float(value) * 100:.1f}%")
            else:
                cells.append(_num(value, digits))
        rows.append(
            f"<tr><th class='row'>{_esc(label)}</th>"
            + "".join(f"<td>{cell}</td>" for cell in cells)
            + "</tr>"
        )
    return (
        '<table class="grid"><thead><tr><th>指标</th>'
        + "".join(f"<th>{_esc(h)}</th>" for h in order)
        + "</tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
    )


def _dimension_table(results: EvalResults, order: Sequence[str]) -> str:
    dimensions = sorted({d.dimension for r in results.records for d in
                         (r.score_for("P1").dimensions if r.score_for("P1") else [])})
    if not dimensions:
        return '<p class="empty">无维度数据。</p>'
    rows: list[str] = []
    for dimension in dimensions:
        cells = []
        for harness in order:
            values = [
                d.final_score
                for record in results.records if record.harness == harness
                for d in (record.score_for("P1").dimensions if record.score_for("P1") else [])
                if d.dimension == dimension and d.final_score is not None
            ]
            cells.append(_num(sum(values) / len(values), 2) if values else "—")
        rows.append(
            f"<tr><th class='row'>{_esc(config.DIMENSION_CN.get(dimension, dimension))}</th>"
            + "".join(f"<td>{cell}</td>" for cell in cells)
            + "</tr>"
        )
    return (
        '<table class="grid"><thead><tr><th>维度（0-5）</th>'
        + "".join(f"<th>{_esc(h)}</th>" for h in order)
        + "</tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
    )


def _harness_cost_formula() -> str:
    """跑批侧成本公式的可读串。

    **不写死数字**：单价已经搬进配置文件（``[pricing]``），把 2.00/0.04/8.00 印在
    说明文字里，改价之后报告会一边按新价算钱、一边用旧价解释算法——两者对不上，
    而读者只会怀疑是算错了。
    """
    row = config.HARNESS_PRICE_FALLBACK

    def _fmt(value: Any) -> str:
        try:
            return f"{float(value):g}"
        except (TypeError, ValueError):
            return "?"

    cached = row.get("cached_input", row.get("input_cached", row.get("input")))
    return (
        f"输入token数 × {_fmt(row.get('input'))} + 输出token数 × {_fmt(row.get('output'))}"
        f" + 缓存token数 × {_fmt(cached)}"
    )


def _cost_points(results: EvalResults, perspective: str) -> list[dict[str, Any]]:
    points: list[dict[str, Any]] = []
    for harness, metrics in results.metrics_by_harness.items():
        summary = next(
            (row for row in results.perspectives.get(perspective, [])
             if row.get("平台") == harness), None
        )
        points.append({
            "harness": harness,
            "x": (metrics or {}).get("总成本(CNY)"),
            "y": (summary or {}).get("正式平均分"),
        })
    return points


# --------------------------------------------------------------------------
# Tab bodies
# --------------------------------------------------------------------------

def _chip(text: str, accent: str | None = None) -> str:
    style = f' style="--c:{accent}"' if accent else ""
    return f'<span class="chip"{style}>{_esc(text)}</span>'


def _section_head(kicker: str, title: str, explainer: str = "") -> str:
    paragraph = f"<p>{_esc(explainer)}</p>" if explainer else ""
    return (
        '<div class="section-head"><div>'
        f'<div class="kicker">{_esc(kicker)}</div><h2>{_esc(title)}</h2></div>'
        f"{paragraph}</div>"
    )


def _manual_ranking_rows(manual: Mapping[str, Any]) -> list[dict[str, Any]]:
    """定稿后的平台排名（本版口径）。

    不再并排「修正前」：本版 P1/P2 只统计共同可评题，而自动基线是整批题集，
    两列放在一起会把题集差算进「修正分差」，读者会误当成人工改分的效果。
    """
    ranking = manual.get("平台排名") or {}
    after = ranking.get("修正后") or {}
    rows: list[dict[str, Any]] = []
    for perspective in PERSPECTIVES:
        for row in after.get(perspective) or []:
            rows.append({
                "视角": PERSPECTIVE_TITLE.get(perspective, perspective),
                "平台": row.get("平台"),
                "排名": row.get("排名"),
                "最终分": row.get("正式平均分"),
            })
    return rows


def _manual_fix_banner(results: EvalResults) -> str:
    """A visible disclosure at the top of the corrected report."""
    manual = manual_fix_summary(results)
    if not manual:
        return ""
    stats = manual.get("统计") or {}
    source_rows = "".join(
        f"<tr><th class='row'>{_esc(item.get('视角'))}</th>"
        f"<td class='left'>{_esc(item.get('文件'))}</td></tr>"
        for item in (manual.get("来源") or [])
    )
    count_rows = "".join(
        f"<tr><th class='row'>{_esc(row.get('视角'))}</th>"
        f"<td>{row.get('06已应用维度数', 0)}</td>"
        f"<td>{row.get('06分数改变数', 0)}</td>"
        f"<td>{row.get('07已应用数', 0)}</td>"
        f"<td>{row.get('07确认P0', 0)} / {row.get('07确认P1', 0)}</td>"
        f"<td>{row.get('07驳回数', 0)}</td>"
        f"<td>{row.get('07证据不足数', 0)}</td></tr>"
        for row in (stats.get(p) or {} for p in PERSPECTIVES)
        if row
    )
    rank_rows = "".join(
        f"<tr><td class='left'>{_esc(row['视角'])}</td>"
        f"<th class='row'>{_esc(row['平台'])}</th>"
        f"<td>{_esc(row['排名'])}</td><td><b>{_num(row['最终分'])}</b></td></tr>"
        for row in _manual_ranking_rows(manual)
    )
    efficiency = manual.get("效率修正") or {}
    return (
        '<article class="card pad" style="border-left:4px solid var(--amber)">'
        '<div class="kicker">Manual review overlay</div>'
        "<h3>本报告是人工修正版，不是纯自动评分</h3>"
        "<p class='lede'>脚本回读了两份人工修改后的 06/07 工作簿，"
        "将人工确认的维度分与 HardGate 裁决写回内存中的评分对象后重新归一化；"
        "原 <code>eval_results.json</code> 与自动版报告均未覆盖。</p>"
        '<div class="grid g2" style="margin-top:14px">'
        '<div><h4>数据来源</h4><div class="scroll"><table class="grid compact">'
        '<thead><tr><th>视角</th><th>文件</th></tr></thead><tbody>'
        f'{source_rows}</tbody></table></div></div>'
        '<div><h4>回读与生效</h4><div class="scroll"><table class="grid compact">'
        '<thead><tr><th>视角</th><th>06 应用</th><th>分数改变</th><th>07 应用</th>'
        '<th>确认 P0/P1</th><th>驳回</th><th>证据不足</th></tr></thead><tbody>'
        f'{count_rows}</tbody></table></div></div></div>'
        '<h4 style="margin-top:18px">定稿后平台排名（本版口径）</h4>'
        '<div class="scroll"><table class="grid compact"><thead><tr>'
        '<th>视角</th><th>平台</th><th>排名</th><th>最终分</th></tr></thead><tbody>'
        f'{rank_rows}</tbody></table></div>'
        f'<p class="qual-note"><b>效率修正：</b>{_esc(efficiency.get("说明") or "无")}</p>'
        '</article>'
    )


def _manual_fix_method(manual: Mapping[str, Any]) -> str:
    """The audit trail: exactly which reviewed rows changed which number."""
    stats = manual.get("统计") or {}
    rows = "".join(
        f"<tr><th class='row'>{_esc(row.get('视角'))}</th>"
        f"<td>{row.get('06已应用维度数', 0)}</td><td>{row.get('06分数改变数', 0)}</td>"
        f"<td>{row.get('07已应用数', 0)}</td><td>{row.get('07确认P0', 0)}</td>"
        f"<td>{row.get('07确认P1', 0)}</td><td>{row.get('07驳回数', 0)}</td>"
        f"<td>{row.get('07证据不足数', 0)}</td></tr>"
        for row in (stats.get(p) or {} for p in PERSPECTIVES) if row
    )
    dim_rows = "".join(
        f"<tr><td class='left'>{_esc(row.get('视角'))}</td>"
        f"<th class='row'>{_esc(row.get('运行ID'))}</th>"
        f"<td class='left'>{_esc(row.get('评分维度'))}</td>"
        f"<td>{_num(row.get('修订前'))}</td><td><b>{_num(row.get('修订后'))}</b></td>"
        f"<td class='left'>{_esc(row.get('人工决定'))}</td>"
        f"<td class='left'>{_esc(row.get('取分依据'))}</td>"
        f"<td class='left'>{_esc(row.get('审核人'))}</td>"
        f"<td class='left'>{_esc(row.get('审核备注'))}</td></tr>"
        for row in (manual.get("维度明细") or [])
        if row.get("是否改变") or row.get("维度ID") == "L2_EFFICIENCY"
    )
    gate_rows = "".join(
        f"<tr><td class='left'>{_esc(row.get('视角'))}</td>"
        f"<th class='row'>{_esc(row.get('HardGate裁决ID'))}</th>"
        f"<td>{_esc(row.get('候选等级'))}</td>"
        f"<td class='left'>{_esc(row.get('触发规则'))}</td>"
        f"<td class='left'>{_esc(row.get('原始人工裁决'))}</td>"
        f"<td>{_num(row.get('调整前分'))}</td><td>{_num(row.get('调整后分'))}</td>"
        f"<td class='left'>{_esc(row.get('人工决定'))}</td>"
        f"<td class='left'>{_esc(row.get('审核人'))}</td>"
        f"<td class='left'>{_esc(row.get('审核备注'))}</td></tr>"
        for row in (manual.get("HardGate明细") or [])
    )
    skipped = len(manual.get("未应用维度") or []) + len(manual.get("未应用HardGate") or [])
    efficiency = manual.get("效率修正") or {}
    blocks = [_section_head(
        "Manual review readback",
        "人工修正回读清单",
        "本页只列已回读并被采用的修订，以及效率取分的专门口径。"
        "未应用的 06 行通常是权重 0、没有可解析的最终分，或不在本视角可评分网格中；"
        "这些行仍保留在原始 xlsx 中，不被静默改分。",
    )]
    blocks.append(
        '<article class="card pad"><div class="scroll"><table class="grid compact">'
        '<thead><tr><th>视角</th><th>06 应用</th><th>分数改变</th><th>07 应用</th>'
        '<th>确认P0</th><th>确认P1</th><th>驳回</th><th>证据不足</th></tr></thead><tbody>'
        f'{rows}</tbody></table></div>'
        f'<p class="qual-note">未应用行：{skipped} 条。效率修正：{_esc(efficiency.get("说明") or "无")}</p>'
        '</article>'
    )
    if dim_rows:
        blocks.append(_section_head("Dimensions", "06 维度分修订", "只显示分数实际变化或 L2 效率修正行。"))
        blocks.append(
            '<article class="card pad"><div class="scroll"><table class="grid compact">'
            '<thead><tr><th>视角</th><th>运行ID</th><th>维度</th><th>原分</th><th>新分</th>'
            '<th>人工决定</th><th>取分依据</th><th>审核人</th><th>审核备注</th></tr></thead><tbody>'
            f'{dim_rows}</tbody></table></div></article>'
        )
    if gate_rows:
        blocks.append(_section_head("HardGate", "07 HardGate 裁决", "确认项按级别封顶或归零；驳回与证据不足不处罚。"))
        blocks.append(
            '<article class="card pad"><div class="scroll"><table class="grid compact">'
            '<thead><tr><th>视角</th><th>裁决ID</th><th>级别</th><th>触发规则</th>'
            '<th>原裁决</th><th>调整前分</th><th>调整后分</th><th>人工决定</th>'
            '<th>审核人</th><th>审核备注</th></tr></thead><tbody>'
            f'{gate_rows}</tbody></table></div></article>'
        )
    return "".join(blocks)


def _overview_view(results: EvalResults, order: Sequence[str]) -> str:
    head = headline(results)
    series = dimension_series(results, order)
    traits = platform_traits(series)
    gap = widest_dimension_gap(series)
    task_gap = widest_task_gap(results)
    can, cannot = can_cannot(results, order)
    unscored = unscored_summary(results)
    gate = hardgate_tally(results)
    manual = manual_fix_summary(results)

    blocks: list[str] = [_section_head(
        "01 / Decision overview",
        "先看结论，再决定看多深",
        "本页只回答三个问题：谁领先、这个领先稳不稳、下一步该补什么证据。",
    )]

    if manual:
        blocks.append(_manual_fix_banner(results))

    # --- verdict hero -----------------------------------------------------
    status_lines = []
    for perspective in PERSPECTIVES:
        row = next((r for r in summary_rows(results, perspective) if r.get("排名") == 1), None)
        if row:
            status_lines.append(
                f'<div class="verdict-fact" style="--c:{harness_accent(str(row["平台"]))}">'
                f'<small>{_esc(PERSPECTIVE_TITLE[perspective])}</small>'
                f'<b>{_esc(row["平台"])} · {_num(row.get("正式平均分"))}</b></div>'
            )
    if head["agree"]:
        verdict = f"{head['leader_p1']} 在两套视角下均列第一"
        verdict_note = (
            f"审阅一 {_num(head['score_p1'])}、审阅二 {_num(head['score_p2'])}"
            + (f"；审阅一对第二名领先 {head['margin_p1']:g} 分。" if head["margin_p1"] is not None else "。")
        )
    else:
        verdict = "两套视角的第一名不同"
        verdict_note = (
            f"审阅一为 {head['leader_p1'] or '—'}，审阅二为 {head['leader_p2'] or '—'}；"
            "名次对视角选择敏感，不能只引用一个总分。"
        )
    next_step = (
        f"每个「题目 × 平台」当前只有 {head['repeats']} 次运行，"
        "名次差无法与采样波动区分；下一步应优先补重复运行，再谈底座决策。"
        if head["repeats"] <= 1
        else "已有重复运行，可开始评估波动区间。"
    )
    blocks.append(
        '<article class="card verdict-hero">'
        '<div class="verdict-main">'
        f'<div class="kicker">Headline verdict</div>'
        f'<h3 class="verdict-status">{_esc(verdict)}</h3>'
        f'<p class="verdict-next">{_esc(verdict_note)}</p>'
        f'<p class="verdict-next muted">{_esc(next_step)}</p></div>'
        f'<div class="verdict-side">{"".join(status_lines)}</div></article>'
    )

    # --- KPI cards --------------------------------------------------------
    blocks.append('<div class="kpi-grid">')
    for card in kpi_cards(results, order):
        blocks.append(
            f'<article class="card kpi" style="--accent:var({card["accent"]})">'
            f'<strong>{_esc(card["value"])}</strong>'
            f'<span>{_esc(card["label"])}</span>'
            f'<small>{_esc(card["sub"])}</small></article>'
        )
    blocks.append("</div>")

    # --- five-layer conclusion -------------------------------------------
    layers: list[tuple[str, str, str]] = []
    layers.append((
        "01", "共同观察",
        f"审阅一由 {head['leader_p1'] or '—'} 领先（{_num(head['score_p1'])}），"
        f"审阅二由 {head['leader_p2'] or '—'} 领先（{_num(head['score_p2'])}）；"
        + ("两套视角名次一致。" if head["agree"] else "两套视角名次不一致。"),
    ))
    if gap:
        dimension, spread, high, low = gap
        layers.append((
            "02", "差异来源",
            f"维度间差距最大的是{config.DIMENSION_CN.get(dimension, dimension)}，"
            f"{high} 比 {low} 高 {spread:g} 分（0–5 分制），是各平台间最可归因的能力差别。",
        ))
    if task_gap:
        task_id, spread, high, low = task_gap
        layers.append((
            "03", "单题极差",
            f"单题分差最大的是 {task_id}：{high} 比 {low} 高 {spread:g} 分，"
            "说明题目难度对平台的区分度并不均匀。",
        ))
    if traits:
        # A platform is characterised by the pair -- what it does better than the
        # others *and* what it gives up -- because the two together are what a
        # reader routes work on.  A list of strengths alone reads as a ranking.
        described = []
        for harness in order:
            entry = traits.get(harness, {})
            strong = entry.get("strong") or []
            weak = entry.get("weak") or []
            if not strong and not weak:
                continue
            parts = []
            if strong:
                parts.append("强于均值的是" + "、".join(
                    config.DIMENSION_CN.get(d, d) for d, _ in strong))
            if weak:
                parts.append("低于均值的是" + "、".join(
                    config.DIMENSION_CN.get(d, d) for d, _ in weak))
            described.append(f"{harness} " + "，".join(parts))
        layers.append((
            "04", "条件化角色",
            "；".join(described) + "。（阈值 ±0.15 分，0–5 分制）"
            if described else "各平台维度均值均接近本轮总体均值，无显著强弱项。",
        ))
    layers.append((
        "05", "下一步",
        next_step,
    ))
    blocks.append('<div class="final-grid">')
    for number, title, body in layers:
        blocks.append(
            f'<article class="card final-layer" data-layer="{number}">'
            f'<div class="layer-no">{number}</div>'
            f'<h4>{_esc(title)}</h4><p>{_esc(body)}</p></article>'
        )
    blocks.append("</div>")

    # --- two perspectives side by side ------------------------------------
    p2_scope = ("纳入效率维度，按实际可评分权重归一"
                if _perspective_includes_efficiency(results, "P2")
                else "排除效率后统一覆盖")
    blocks.append(_section_head(
        "Dual perspective",
        "同一批证据，两套价值函数",
        f"审阅一按实际可评分权重归一（含效率），审阅二{p2_scope}；"
        "两套分数并列保留，不合并成第三套总分。",
    ))
    blocks.append('<div class="grid g2">')
    for perspective in PERSPECTIVES:
        rows = summary_rows(results, perspective)
        items = "".join(
            f'<li><span class="rank-no">{_esc(row.get("排名"))}</span>'
            f'<span class="rank-name" style="--c:{harness_accent(str(row["平台"]))}">'
            f'{_esc(row["平台"])}</span>'
            f'<b>{_num(row.get("正式平均分"))}</b>'
            f'<small>可评分 {_esc(row.get("可评分运行数"))}/{_esc(row.get("运行数"))} · '
            f'有效权重 {_num(row.get("平均有效权重"), 1)}</small></li>'
            for row in rows
        )
        blocks.append(
            f'<article class="card pad"><div class="kicker">{_esc(perspective)}</div>'
            f'<h3>{_esc(PERSPECTIVE_TITLE[perspective])}</h3>'
            f'<ul class="rank-list">{items}</ul>'
            f'<p class="qual-note">{_esc(_perspective_note(results, perspective))}</p></article>'
        )
    blocks.append("</div>")

    # --- can / cannot -----------------------------------------------------
    blocks.append(_section_head(
        "Claim boundary",
        "本轮能说什么，不能说什么",
        "左侧由已计算出的数值直接支持；右侧是实验设计本身的边界，不是数据质量问题。",
    ))
    blocks.append(
        '<div class="decision-grid">'
        '<article class="card decision can"><div class="kicker">Supported</div>'
        '<h3>可以说</h3><ul>'
        + "".join(f"<li>{_esc(item)}</li>" for item in can)
        + '</ul></article>'
        '<article class="card decision cannot"><div class="kicker">Not supported</div>'
        '<h3>不能说</h3><ul>'
        + "".join(f"<li>{_esc(item)}</li>" for item in cannot)
        + "</ul></article></div>"
    )

    # --- gaps and hardgates ----------------------------------------------
    if unscored:
        rows = "".join(
            f"<tr><th class='row'>{_esc(row['dimension_cn'])}</th>"
            f"<td>{_esc(row['weight_text'])}</td>"
            f"<td>{row['runs']}</td>"
            f"<td>{_esc('、'.join(STATUS_CN.get(s, s) for s in sorted(row['statuses'])))}</td>"
            f"<td>{_esc('、'.join(sorted(row['causes'])) or '—')}</td></tr>"
            for row in unscored
        )
        blocks.append(
            '<div class="grid g2" style="margin-top:16px">'
            '<article class="card pad"><div class="kicker">Score gaps</div>'
            '<h3>不可评分维度</h3>'
            '<p class="qual-note">缺口不按 0 分填充：该维度同时从分子与分母中移除，'
            '正式分按实际可评分权重归一。</p>'
            '<table class="grid compact"><thead><tr><th>维度</th><th>权重</th>'
            f"<th>运行数</th><th>状态</th><th>根因</th></tr></thead><tbody>{rows}</tbody></table>"
            "</article>"
            '<article class="card pad"><div class="kicker">HardGate</div>'
            '<h3>硬门候选与裁决状态</h3>'
            f'<p class="qual-note">P0 ×{gate["P0"]}、P1 ×{gate["P1"]}，'
            f'涉及 {gate["runs"]} 次运行；'
            + (
                f'人工审核确认 {gate["confirmed"]} 条、驳回 {gate["rejected"]} 条、'
                f'证据不足待补 {gate["insufficient_evidence"]} 条、待裁决 {gate["pending"]} 条；'
                "确认项已按 P0/P1 封顶或归零，正式分为重算后的条件分。</p>"
                if manual else
                "全部处于待人工裁决状态，故正式分仍为原始分，未按 0 分或封顶 59 分改写。</p>"
            )
            +
            '<div class="gate-strip">'
            f'<div class="gate-cell" style="--c:var(--red)"><b>{gate["P0"]}</b><small>P0 候选</small></div>'
            f'<div class="gate-cell" style="--c:var(--amber)"><b>{gate["P1"]}</b><small>P1 候选</small></div>'
            f'<div class="gate-cell" style="--c:var(--muted)"><b>{gate["pending"]}</b><small>待裁决</small></div>'
            f'<div class="gate-cell" style="--c:var(--teal)"><b>{gate["confirmed"]}</b><small>已确认</small></div>'
            f'<div class="gate-cell" style="--c:var(--muted)"><b>{gate["rejected"]}</b><small>驳回</small></div>'
            "</div></article></div>"
        )

    blocks.append(
        '<div class="cta-row">'
        '<button class="cta primary" data-goto="tasks" type="button">进入逐题工作台</button>'
        '<button class="cta" data-goto="platforms" type="button">查看平台对比</button>'
        '<button class="cta" data-goto="method" type="button">查看方法与限制</button>'
        "</div>"
    )

    return "".join(blocks)


def _perspective_includes_efficiency(
    results: EvalResults, perspective: str
) -> bool:
    """Whether this rendered perspective actually carries efficiency scores."""
    for record in results.records:
        score = record.score_for(perspective)
        if score is None:
            continue
        row = next(
            (d for d in score.dimensions if d.dimension == "L2_EFFICIENCY"),
            None,
        )
        if row is not None and getattr(row, "score_status", "") != "excluded_by_policy":
            return True
    return False


def _perspective_note(results: EvalResults, perspective: str) -> str:
    if perspective == "P1":
        return ("按实际可评分权重归一：不可评分维度同时移出分子与分母，"
                "因此低覆盖运行会以较低的「平均有效权重」显形，而不是以低分显形。")
    if _perspective_includes_efficiency(results, "P2"):
        return ("九维同口径，效率维度也进入分子与分母；与审阅一的差额主要来自"
                "人工修订、HardGate 与可评分权重覆盖，而不是效率被排除。")
    return ("按政策排除效率维度后统一覆盖，回答「除去效率，能力覆盖到什么程度」；"
            "与审阅一的差额主要来自效率与权重口径。")


def _platforms_view(results: EvalResults, order: Sequence[str]) -> str:
    series = dimension_series(results, order)
    traits = platform_traits(series)

    blocks: list[str] = [_section_head(
        "02 / Capability map",
        "四个平台的能力结构，不是一条单向排行榜",
        "先看排名与维度画像，再看每个平台强在哪里、弱在哪里，最后看效果与成本的取舍。",
    )]

    blocks.append('<div class="grid g2">')
    for perspective in PERSPECTIVES:
        rows = summary_rows(results, perspective)
        blocks.append(
            f'<article class="card pad"><div class="kicker">{_esc(perspective)}</div>'
            f'<h3>{_esc(PERSPECTIVE_TITLE[perspective])}</h3>'
            + _ranking_svg(rows, order, PERSPECTIVE_TITLE[perspective])
            + "</article>"
        )
    blocks.append("</div>")

    # --- per-platform portraits ------------------------------------------
    blocks.append(_section_head(
        "Platform portraits",
        "每个平台强在哪一维、弱在哪一维",
        "强弱是相对本轮各平台均值而言的（阈值 ±0.15 分，0–5 分制），"
        "不是绝对水平；括号内为该维度相对均值的偏移。",
    ))
    blocks.append('<div class="profiles">')
    for harness in order:
        rows = {p: next((r for r in summary_rows(results, p) if r.get("平台") == harness), {})
                for p in PERSPECTIVES}
        strong = traits.get(harness, {}).get("strong") or []
        weak = traits.get(harness, {}).get("weak") or []
        traits_html = "".join(
            f'<span class="trait">{_esc(config.DIMENSION_CN.get(d, d))} {delta:+.2f}</span>'
            for d, delta in strong
        ) + "".join(
            f'<span class="trait risk">{_esc(config.DIMENSION_CN.get(d, d))} {delta:+.2f}</span>'
            for d, delta in weak
        )
        if not traits_html:
            traits_html = '<span class="trait">各维度均接近本轮均值</span>'
        blocks.append(
            f'<article class="card profile" style="--c:{harness_accent(harness)}">'
            f'<div class="profile-head"><div><div class="kicker">{_esc(harness)}</div>'
            f'<h3>{_esc(harness)}</h3></div>'
            f'<div class="pair"><b>{_num(rows["P1"].get("正式平均分"))}</b>'
            f'<span>{_num(rows["P2"].get("正式平均分"))}</span></div></div>'
            f'<div class="profile-role"><b>可评分：</b>'
            f'{_esc(rows["P1"].get("可评分运行数"))}/{_esc(rows["P1"].get("运行数"))} 次 · '
            f'平均有效权重 {_num(rows["P1"].get("平均有效权重"), 1)} · '
            f'Direct {_num(rows["P1"].get("Direct平均分"))} / '
            f'Dynamic {_num(rows["P1"].get("Dynamic平均分"))}</div>'
            f'<div class="traits">{traits_html}</div></article>'
        )
    blocks.append("</div>")

    # --- radar + dimension means -----------------------------------------
    blocks.append('<div class="grid g2" style="margin-top:16px">')
    blocks.append(
        '<article class="card pad"><div class="kicker">Dimension radar</div>'
        "<h3>维度画像（0–5 分制）</h3>"
        + _radar_svg(series, order, "各平台维度均值")
        + _legend(order)
        + "</article>"
    )
    blocks.append(
        '<article class="card pad"><div class="kicker">Dimension means</div>'
        "<h3>维度均值明细</h3>"
        + '<div class="scroll">' + _dimension_table(results, order) + "</div>"
        + '<p class="qual-note">“—”表示该维度在该平台的所有运行上都不可评分，'
        "未以 0 分参与均值。</p></article>"
    )
    blocks.append("</div>")

    # --- mode split -------------------------------------------------------
    blocks.append(_section_head(
        "Direct vs Dynamic",
        "复杂任务是否出现衰减",
        "Direct 为事实、集合与格式闭合题，Dynamic 为需要规划与收敛的复杂题；"
        "两组柱高之差即该平台的复杂任务衰减幅度。",
    ))
    blocks.append(
        '<article class="card pad">'
        + _mode_bars_svg(summary_rows(results, "P1"), order, "Direct 与 Dynamic 平均分")
        + "</article>"
    )

    # --- effect versus cost ----------------------------------------------
    blocks.append(_section_head(
        "Effect versus cost",
        "效果与成本的取舍",
        "成本按统一单价表估算，且只算跑批侧（不含 Judge 与动态 Gold，全账见「成本总账」）："
        "输入 2 元、输出 8 元、缓存命中 0.04 元（每百万 tokens）；"
        "成本量级相差过大时横轴改为对数刻度，已在轴标签中注明。",
    ))
    blocks.append('<div class="grid g2">')
    for perspective in PERSPECTIVES:
        blocks.append(
            f'<article class="card pad"><div class="kicker">{_esc(perspective)}</div>'
            f'<h3>{_esc(PERSPECTIVE_TITLE[perspective])}</h3>'
            + _pareto_svg(_cost_points(results, perspective), order, "效果与成本")
            + "</article>"
        )
    blocks.append("</div>")

    return "".join(blocks)


def _task_card(results: EvalResults, task_id: str, order: Sequence[str]) -> str:
    question = results.questions.get(task_id)
    flags = task_flags(results, task_id)
    records = {r.harness: r for r in results.records if r.task_id == task_id}
    minis = []
    for harness in order:
        record = records.get(harness)
        p1 = record.score_for("P1") if record else None
        p2 = record.score_for("P2") if record else None
        minis.append(
            f'<div class="mini" style="--c:{harness_accent(harness)}">'
            f'<small>{_esc(harness)}</small>'
            f'<b>{_num(p1.official_score if p1 else None, 1)}</b>'
            f'<span>{_num(p2.official_score if p2 else None, 1)}</span></div>'
        )
    badges = []
    if "hardgate" in flags:
        badges.append('<span class="badge risk">HardGate</span>')
    if "dispute" in flags:
        badges.append('<span class="badge warn">视角分歧</span>')
    if "gap" in flags:
        badges.append('<span class="badge muted">有缺口</span>')
    if "not_scorable" in flags:
        badges.append('<span class="badge muted">不可评·无实质答案</span>')
    mode = task_mode(results, task_id)
    tag = seq_tag(results, task_id)
    return (
        f'<article class="card task-card" data-task="{_esc(task_id)}" '
        f'data-seq="{_esc(tag)}" '
        f'data-mode="{_esc(mode)}" data-flags="{" ".join(flags)}" tabindex="0" role="button">'
        f'<header><b>{_esc(task_id)}</b>'
        + (f'<span class="seq">{_esc(tag)}</span>' if tag else "")
        + (f'<span class="tag">{_esc(mode)}</span>' if mode else "")
        + (f'<span class="tag">{_esc(question.task_type)}</span>' if question and question.task_type else "")
        + (f'<span class="tag">{_esc(question.scorecard_id)}</span>' if question and question.scorecard_id else "")
        + "</header>"
        f'<p class="q">{_esc(_truncate(question.query if question else "", 72))}</p>'
        f'<div class="mini-scores">{"".join(minis)}</div>'
        f'<footer class="badges">{"".join(badges)}'
        f'<span class="hint">点击查看逐维度明细</span></footer></article>'
    )


def _tasks_view(results: EvalResults, order: Sequence[str]) -> str:
    task_ids = sorted({r.task_id for r in results.records})
    modes: dict[str, int] = {}
    for task_id in task_ids:
        mode = task_mode(results, task_id) or "未标注"
        modes[mode] = modes.get(mode, 0) + 1
    flags = {task_id: task_flags(results, task_id) for task_id in task_ids}
    counts = {
        "all": len(task_ids),
        "hardgate": sum(1 for f in flags.values() if "hardgate" in f),
        "dispute": sum(1 for f in flags.values() if "dispute" in f),
        "gap": sum(1 for f in flags.values() if "gap" in f),
        "not_scorable": sum(1 for f in flags.values() if "not_scorable" in f),
    }

    blocks: list[str] = [_section_head(
        "03 / Task workbench",
        "逐题工作台",
        "卡片展示每题的平台 × 视角分数；点击任一卡片查看题面、逐维度评分来源、"
        "HardGate 与证据摘录。",
    )]

    # 本版剔了题就必须在这一页说清楚：下面的矩阵与排名是「剩下的题」的分母，
    # 而「方法与限制」页的 Gold 覆盖、运行分母记的是整批。两套分母不写明，
    # 读者会去对账，然后把差额当成报告算错了。
    exclusion = (results.diagnostics or {}).get("本版剔除") or {}
    if exclusion:
        excluded_tasks = list(exclusion.get("任务") or [])
        blocks.append(
            f'<p class="qual-note">本版剔除 {len(excluded_tasks)} 道题'
            f'（{"、".join(excluded_tasks)}）：排名与逐题结论只覆盖剩下的 '
            f'{exclusion.get("本版任务数")} 道题。批次本身的口径没变——「Gold 对照」'
            f'「运行分母」这类批级数字记的仍是整批 {exclusion.get("批次任务数")} 题，'
            '与本页的分母不同源，不要互相加减。</p>'
        )
    filters = ['<button class="filter active" data-filter="all">全部 · %d</button>' % counts["all"]]
    for mode, count in sorted(modes.items()):
        filters.append(
            f'<button class="filter" data-filter="mode:{_esc(mode)}">'
            f"{_esc(mode)} · {count}</button>"
        )
    filters.append(f'<button class="filter" data-filter="dispute">视角分歧 · {counts["dispute"]}</button>')
    filters.append(f'<button class="filter" data-filter="hardgate">HardGate · {counts["hardgate"]}</button>')
    filters.append(f'<button class="filter" data-filter="gap">有缺口 · {counts["gap"]}</button>')
    filters.append(
        f'<button class="filter" data-filter="not_scorable">'
        f'不可评 · {counts["not_scorable"]}</button>'
    )
    filters.append('<input class="search" id="taskSearch" type="search" '
                   'placeholder="搜索任务编号 / 题号（如 q31）或题面…">')
    filters.append('<span class="count" id="taskCount"></span>')
    blocks.append(f'<div class="filters">{"".join(filters)}</div>')

    blocks.append('<div class="task-grid" id="taskGrid">')
    blocks.append("".join(_task_card(results, task_id, order) for task_id in task_ids))
    blocks.append("</div>")

    blocks.append(_section_head(
        "Score matrix",
        "逐题分数矩阵（审阅一）",
        "行=题目，列=平台，格子里的数字是这一格的正式分（百分制）；按分数段着色："
        "＜30 红、30—60 黄、60—80 蓝、80—90 青、≥90 绿。灰色表示该题该平台"
        "无可评分结果（含无实质答案）。",
    ))
    blocks.append('<div class="scroll">' + _heatmap_html(results, order, "P1") + "</div>")
    blocks.append(_score_band_legend())

    return "".join(blocks)


def _money(amount: Any, currency: str) -> str:
    try:
        value = float(amount or 0)
    except (TypeError, ValueError):
        return "—"
    symbol = {"CNY": "¥", "USD": "$"}.get(currency, f"{currency} " if currency else "")
    digits = 6 if 0 < abs(value) < 0.01 else 4
    return f"{symbol}{value:,.{digits}f}"


def _delta(amount: Any, currency: str) -> str:
    """成本总账的「留痕」列：重算值与记录值之差。

    亚分级的零头来自「每条 run 记录时各自四舍五入到 6 位、再相加」，不是算错了，
    所以按 4 位显示：真正需要警惕的是「对不上一个数量级」那种差异。完全一致时写
    ``0.0000``，让读者一眼看出这里不是空着，而是**核对过了**。
    """
    try:
        value = float(amount or 0)
    except (TypeError, ValueError):
        return "—"
    if abs(value) < 5e-5:
        value = 0.0
    symbol = {"CNY": "¥", "USD": "$"}.get(currency, f"{currency} " if currency else "")
    return f"{symbol}{value:,.4f}"


def _price_basis(row: Mapping[str, Any]) -> str:
    """这一行的金额是按哪条单价算的，以及单价本身——改价之后能一眼看出用的是哪版。"""
    key = str(row.get("price_key") or "").strip() or "默认兜底行"
    def _fmt(value: Any) -> str:
        try:
            return f"{float(value):g}"
        except (TypeError, ValueError):
            return "?"
    return (f"{key}：输入 {_fmt(row.get('price_input'))} / "
            f"缓存 {_fmt(row.get('price_cached'))} / "
            f"输出 {_fmt(row.get('price_output'))}")


def _cost_view(results: EvalResults, order: Sequence[str]) -> str:
    """整批模型账单：跑批（含子 Agent）+ Judge + 动态 Gold。

    ``results.records`` 一定在，所以旧批次（payload 里还没有 ``harness``）也能
    在重渲染时补出跑批成本，而不是只显示评委那一半。
    """
    order = list(order) or platform_order(results)
    book = _cost_ledger(results)
    payload = book["payload"]
    judges = book["judges"]
    gold = book["gold"]
    harness = book["harness"]
    rate = book["rate"]
    totals = book["totals"]
    layers = payload.get("layers") or {}

    blocks: list[str] = [_section_head(
        "05 / Cost ledger",
        "成本总账：跑批 + Judge + 动态 Gold 的完整模型账单",
        "这一页把一批评测的模型花费合成一本账：各被测平台跑批（含子 Agent）、"
        "J1/J2 与 C1 评委、动态 Gold 生成。跑批与 Qwen 评委是人民币，"
        "Claude 评委与 Gold 是美元；分币种金额是权威口径，合计行按可配置汇率折算。",
    )]

    harness_runs = int(harness.get("runs") or 0)
    gold_runs = int(gold.get("runs") or 0)
    if not judges and not gold_runs and not harness_runs:
        blocks.append(
            '<p class="qual-note">本批没有落盘的成本数据。旧批次（在本功能上线前'
            "跑的）既没有「评测成本」字段，也没有可读的 runlog 计量；重跑 eval 或 all 后会生成。</p>"
        )
        return "".join(blocks)

    judge_calls = sum(int(item.get("calls") or 0) for item in judges)

    chips = [
        _chip(f"跑批运行 {harness_runs:,} 次"),
        _chip(f"Judge 调用 {judge_calls:,} 次"),
        _chip(f"Gold 运行 {gold_runs:,} 次"),
    ]
    for currency, amount in sorted((totals.get("harness") or {}).items()):
        chips.append(_chip(f"跑批成本 {_money(amount, currency)}"))
    for currency, amount in sorted((totals.get("evaluation") or {}).items()):
        chips.append(_chip(f"评测成本 {_money(amount, currency)}"))
    for currency, amount in sorted((totals.get("grand_cny") or {}).items()):
        chips.append(_chip(f"全部模型成本 ≈ {_money(amount, currency)}"))
    blocks.append('<div class="chips">' + "".join(chips) + "</div>")

    # --- harness batch -------------------------------------------------
    blocks.append(_section_head(
        "Harness batch",
        "被测各平台的 Token 与成本",
        "只列实际算费用用到的三项 token：输入（未命中缓存）、输出、缓存命中；"
        "父会话与子 Agent 已合并计入同一行。成本按 "
        + _harness_cost_formula() + " 计（元/百万 tokens）。",
    ))
    blocks.append(_token_composition_html(results, order))

    # --- judges --------------------------------------------------------
    rows = []
    for item in judges:
        tokens = item.get("tokens") or {}
        cost = item.get("cost") or {}
        cost_text = "、".join(_money(v, c) for c, v in sorted(cost.items())) or "—"
        rows.append(
            f'<tr><th class="row">{_esc(item.get("judge_id") or "—")}</th>'
            f'<td class="left">{_esc(_display_model(item.get("model") or "未标注"))}</td>'
            f'<td>{int(item.get("calls") or 0):,}</td>'
            f'<td>{int(item.get("ok_calls") or 0):,}</td>'
            f'<td>{int(item.get("failed_calls") or 0):,}</td>'
            f'<td>{float(tokens.get("input_tokens") or 0):,.0f}</td>'
            f'<td>{float(tokens.get("output_tokens") or 0):,.0f}</td>'
            f'<td>{float(tokens.get("cached_tokens") or 0):,.0f}</td>'
            f'<td class="left">{_esc(cost_text)}</td></tr>'
        )
    blocks.append(_section_head(
        "Judges",
        "J1 / J2 逐题评分、C1 多答案比较的调用量",
        "token 三项按实际算费用用到的口径列：输入（未命中缓存）、输出、缓存命中。"
        "调用次数按已落盘的 JudgeOutput / 比较 Judge 逐条计数。",
    ))
    blocks.append(
        '<div class="scroll"><table class="grid compact"><thead><tr>'
        '<th style="white-space:nowrap">评委</th><th>模型</th><th>调用</th><th>成功</th><th>失败</th>'
        "<th>输入token数</th><th>输出token数</th><th>缓存token数</th><th>成本</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
    )

    layer_rows = []
    for key, label in (("layer1a", "Layer 1A 逐题绝对分"),
                       ("layer1b", "Layer 1B 多答案比较")):
        layer = layers.get(key) or {}
        tokens = layer.get("tokens") or {}
        cost = layer.get("cost") or {}
        layer_rows.append(
            f'<tr><th class="row">{_esc(label)}</th>'
            f'<td>{float(tokens.get("input_tokens") or 0):,.0f}</td>'
            f'<td>{float(tokens.get("output_tokens") or 0):,.0f}</td>'
            f'<td>{float(tokens.get("cached_tokens") or 0):,.0f}</td>'
            f'<td class="left">{_esc("、".join(_money(v, c) for c, v in sorted(cost.items())) or "—")}</td></tr>'
        )
    blocks.append(
        '<div class="scroll"><table class="grid compact"><thead><tr>'
        "<th>层级</th><th>输入token数</th><th>输出token数</th><th>缓存token数</th><th>成本</th>"
        f"</tr></thead><tbody>{''.join(layer_rows)}</tbody></table></div>"
    )

    gold_tokens_map = gold.get("tokens") or {}
    gold_cost = gold.get("cost") or {}
    gold_label = f'动态 Gold（生成者 {gold.get("harness") or config.GOLD_HARNESS}）'
    gold_row = (
        f'<tr><th class="row">{_esc(gold_label)}</th>'
        f'<td class="left">{_esc(_display_model(gold.get("model") or "未标注"))}</td>'
        f'<td>{int(gold.get("runs") or 0):,}</td>'
        f'<td>{float(gold_tokens_map.get("input_tokens") or 0):,.0f}</td>'
        f'<td>{float(gold_tokens_map.get("output_tokens") or 0):,.0f}</td>'
        f'<td>{float(gold_tokens_map.get("cached_tokens") or 0):,.0f}</td>'
        f'<td class="left">{_esc("、".join(_money(v, c) for c, v in sorted(gold_cost.items())) or "—")}</td></tr>'
    )
    blocks.append(_section_head(
        "Dynamic Gold",
        "动态 Gold：与各被测平台同批跑出来的那一份",
        f"Gold 生成者（{gold.get('harness') or config.GOLD_HARNESS}）与各被测平台同题同刻作答，它的 token 花在跑批阶段，"
        "但记在评测账上——没有这一跑就没有本批的动态 Gold。",
    ))
    blocks.append(
        '<div class="scroll"><table class="grid compact"><thead><tr>'
        "<th>来源</th><th>模型</th><th>运行</th><th>输入token数</th><th>输出token数</th>"
        "<th>缓存token数</th><th>成本</th>"
        f"</tr></thead><tbody>{gold_row}</tbody></table></div>"
    )
    if gold.get("repriced"):
        blocks.append(
            '<p class="qual-note">'
            f"<b>这一段是补算的：</b>本批采集成本时，价目表里还没有 "
            f"「{_esc(_display_model(gold.get('model') or '未标注'))}」这一行的单价，所以当时落盘的金额是空的；"
            f"现按当前价目（命中 <code>{_esc(str(gold.get('repriced_with') or ''))}</code>）"
            "用**原样冻结的 token 数**重算，没有重跑、也没有重新调用任何模型。"
            + (f"算式：<code>{_esc(str(gold.get('formula') or ''))}</code>。" if gold.get("formula") else "")
            + "</p>"
        )

    total_rows = []
    labels = (
        ("harness", "跑批合计（各被测平台）"),
        ("judges", "评委合计"),
        ("gold", "Gold 合计"),
        ("evaluation", "评测侧合计（Judge + Gold）"),
        ("grand", "全部合计（原币种并列）"),
        ("grand_cny", f"全部折人民币（1 USD = {rate:g} CNY）"),
    )
    for key, label in labels:
        for currency, amount in sorted((totals.get(key) or {}).items()):
            total_rows.append(
                f'<tr><th class="row">{_esc(label)}</th><td>{_esc(currency)}</td>'
                f'<td class="left">{_esc(_money(amount, currency))}</td></tr>'
            )
    if total_rows:
        blocks.append(_section_head(
            "Ledger",
            "总账：三段花费与折算合计",
            "原币种行是权威口径；最后一行只把美元按固定汇率折成人民币，"
            "用于回答「这一批大概花了多少钱」，不用于对外报价。",
        ))
        blocks.append(
            '<div class="scroll"><table class="grid compact"><thead><tr>'
            "<th>口径</th><th>币种</th><th>金额</th>"
            f"</tr></thead><tbody>{''.join(total_rows)}</tbody></table></div>"
        )

    # 旧 payload 的价目表是采集时快照，可能还不认识后来补价的后端模型
    # （本批的 Gold 就是 deepseek-v4-1-flash-260910）。以当前表补齐，保证
    # 表里列出的每个已计费模型都能找到单价。
    pricing = {**config.EVAL_MODEL_PRICES, **(payload.get("pricing") or {})}
    price_rows = []
    for model, row in pricing.items():
        cached = row.get("cached_input")
        price_rows.append(
            f'<tr><th class="row">{_esc(_display_model(model))}</th>'
            f'<td>{_num(row.get("input"), 4)}</td>'
            f'<td>{_num(cached, 4) if cached is not None else "未提供（按输入价）"}</td>'
            f'<td>{_num(row.get("output"), 4)}</td>'
            f'<td>{_esc(row.get("currency") or "")}</td></tr>'
        )
    blocks.append(_section_head(
        "Pricing",
        "单价表",
        "单位：每百万 tokens。价格只用于把已记录的 token 折算成金额，不参与任何评分。",
    ))
    blocks.append(
        '<div class="scroll"><table class="grid compact"><thead><tr>'
        "<th>模型</th><th>输入</th><th>缓存命中</th><th>输出</th><th>币种</th>"
        f"</tr></thead><tbody>{''.join(price_rows)}</tbody></table></div>"
    )
    harness_price = harness.get("pricing") or {}
    if harness_price:
        blocks.append(
            '<p class="qual-note">跑批各平台统一价目（CNY / 百万 tokens）：'
            f"输入 {_num(harness_price.get('input'), 2)}、"
            f"缓存命中 {_num(harness_price.get('input_cached'), 2)}、"
            f"输出 {_num(harness_price.get('output'), 2)}。</p>"
        )

    # 说明按**当前**口径现生成，不印冻结包里的旧 notes：旧批次那几句是当时写的，
    # 措辞会对不上现在纸上画的表（例如旧文字说「未匹配价格」，而页面已按新价目补算）。
    notes = UC.notes_for(judges, gold, harness, rate)
    if notes:
        blocks.append(
            '<p class="qual-note">' + "<br>".join(_esc(item) for item in notes) + "</p>"
        )
    return "".join(blocks)


def _metrics_view(results: EvalResults, order: Sequence[str]) -> str:
    blocks: list[str] = [_section_head(
        "04 / Objective measurement",
        "客观计量：耗时、Token、工具调用与成本",
        "这些数值直接来自跑批 trace，不经 Judge 判断；用于解释分数差异的生产代价。",
    )]
    blocks.append('<div class="scroll">' + _metrics_table(results, order) + "</div>")
    blocks.append(_token_composition_html(results, order))
    blocks.append(
        '<p class="qual-note">这里的成本只覆盖跑批侧：' + _harness_cost_formula()
        + "（元/百万 tokens，父会话与子 Agent 分别计入）。工具成功率为「无错误记录的调用数 ÷ 总调用数」，"
        "来自跑批记录的工具调用明细。未取到单价的模型只报 Token 并标注，不计入成本合计；"
        "Judge 与动态 Gold 的另一半账、以及整批合计见「成本总账」页。</p>"
    )
    # 同一张表里「子Agent工具调用数」和「子Agent数」只差两个字，含义却是
    # 「子会话内部发了多少次工具调用」与「子会话本身有几个」。不写清楚，
    # 读数的人一定会把二者混成一个数——实测已经混过一次。
    blocks.append(
        '<p class="qual-note">「总工具调用数」= 父会话 + 子 Agent 的工具调用（与 token 三行同口径），'
        '「取数工具调用数」是其中的取数子集，不会超过总数；取数工具统计父会话与子 Agent 合计发起的数据查询类 '
        "MCP 工具（聚源/恒生 gildata，如 FinQuery、AnnouncementData），不含 MCP 自省调用；"
        "「子Agent数 / 子Agent调用比例 / 平均每题子Agent数 / 单题最多子Agent数」统计的是子 Agent "
        "会话本身的数量与覆盖，与上面「子Agent工具调用数」（子会话内部发了多少次工具调用）不是同一件事。"
        "某平台若恒为 0，多为其运行环境不支持派生子 Agent（如无 Gateway），报告不据此判定能力高低。</p>"
    )

    blocks.append(_section_head(
        "Efficiency budget",
        "效率预算占用",
        "预算为冻结的逐题绝对预算（耗时 / 工具调用 / 可计费 Token / 重试）；"
        "占用率 = 实际值 ÷ 该题预算，取各指标最差者决定效率维度得分。",
    ))
    blocks.append(
        '<div class="scroll">' + _efficiency_html(results, order) + "</div>"
    )
    # 这张表是**按平台**列出来的，最容易被读成效率排名。资产一旦声明跨平台不可比，
    # 就必须在这里把话说明白：排不了名不是因为没算，是因为口径不允许（§12.4 第二道门）。
    process = (results.layer_status or {}).get("layer2") or {}
    rankable_note = ""
    if process and process.get("efficiency_rankable") is False:
        # 冻结的 layer2 状态里仍写着「三平台统一排除」；平台集已扩到四家，
        # 原句改成「各平台 / 平台」后再展示，避免与参评平台数冲突。
        reason = str(process.get("efficiency_rankable_reason") or "")
        reason = reason.replace("三平台统一排除", "各平台统一排除").replace(
            "对三个平台排名", "对平台排名"
        )
        excluded = int(process.get("efficiency_excluded_tasks") or 0)
        rankable_note = (
            f"<b>本表不构成跨平台效率排名。</b>{_esc(reason)}"
            + (f"（效率可比被排除 {excluded} 道题。）" if excluded else "")
        )
    blocks.append(
        '<p class="qual-note">条形超过 100% 刻度线即为超预算；'
        "这里展示的是各指标占用率的均值，效率维度的正式得分取其最差指标，"
        "因此均未超预算仍可能因单一指标触顶而失分。"
        + rankable_note + "</p>"
    )

    # Layer 2 的另外两维（功能路径 / 失败恢复）为什么没有分：给一个可扫的摘要，
    # 明细表在「相对比较」页的门禁下方——同一份数据只展开一次。
    audit = process.get("trace_field_audit") or {}
    blocked = process.get("process_contract_blocked_labels") or []
    if process and (blocked or audit):
        coverage = audit.get("coverage_by_priority") or {}
        deferred = process.get("process_contract_deferred") or {}
        chips = "".join([
            _chip(f"功能路径 T/P 可评分 {int(process.get('process_contract_scoring_ready') or 0)}"
                  f" / {int(process.get('process_contract_tasks') or 0)}"),
            _chip(f"仍缺合同项 {len(blocked)}"),
            _chip(f"本轮暂缓（不挡出分） {len(deferred)}"),
        ] + [_chip(f"{p} 字段覆盖 {coverage[p] * 100:.1f}%")
             for p in ("P0", "P1", "P2") if p in coverage])
        names = "、".join(str(b.get("name_cn") or b.get("item")) for b in blocked)
        note = ["功能路径按 T（工具调用成功率）×0.4 + P（必要工具命中率）×0.6 出分；"
                "T/P 的调用量按「父会话 + 子 Agent」合并计（子 Agent 调了工具也算），"
                "P 的分母来自题集「必有数据工具」（题卡「模式/能力路径/工具参考」那一格，"
                "或旧版题集的「参考工具（非强制）」列）；"
                "失败恢复改由 Judge 承担（自动 V/R 公式本轮暂缓）。"]
        if blocked:
            note.append("过程合同仍缺 " + _esc(names) + "：缺项维度记 UNKNOWN，"
                        "**不是 0 分**——合同缺位时没有权威的分子分母，"
                        "折成 0 会把「没判」说成「没做」。")
        else:
            note.append("功能路径 T/P 的合同项（必要工具）已齐全；缺项维度记 UNKNOWN，"
                        "**不是 0 分**。")
        note.append("缺项清单、Trace 采集覆盖率与逐字段挡住的维度见「相对比较」页。")
        blocks.append(
            '<div class="chips">' + chips + "</div>"
            + '<p class="qual-note">' + "".join(note) + "</p>"
        )

    # Per-run detail, so a reader can check any single number.
    rows = []
    for record in sorted(results.records, key=lambda r: (r.task_id, r.harness)):
        score = record.score_for("P1")
        runlog = getattr(record, "runlog", None) or {}
        telemetry = runlog.get("telemetry") or {}
        agents = runlog.get("agents") or {}
        child = agents.get("tokens") or {}
        parent_raw = float(telemetry.get("input_tokens") or 0.0)
        parent_cached = float(telemetry.get("cached_read_tokens") or 0.0)
        parent_fresh, _ = fresh_and_cached(parent_raw, parent_cached)
        parent_output = float(telemetry.get("output_tokens") or 0.0)
        parent_billable = float(getattr(record.metrics, "billable_tokens_parent", None) or (parent_fresh + parent_output))
        child_output = float(child.get("output") or 0.0)
        child_billable = float(getattr(record.metrics, "billable_tokens_subagent", None) or 0.0)
        rows.append(
            f'<tr><th class="row">{_esc(record.task_id)}</th>'
            f'<td class="left" style="color:{harness_colour(record.harness, order)};'
            f'font-weight:600">{_esc(record.harness)}</td>'
            f'<td>{_num(record.metrics.latency_seconds, 1)}</td>'
            f'<td>{_num(record.metrics.tool_calls, 0)}</td>'
            f'<td>{_num(parent_raw, 0)}</td>'
            f'<td>{_num(parent_cached, 0)}</td>'
            f'<td>{_num(parent_fresh, 0)}</td>'
            f'<td>{_num(parent_output, 0)}</td>'
            f'<td>{_num(parent_billable, 0)}</td>'
            f'<td>{_num(child_output, 0)}</td>'
            f'<td>{_num(child_billable, 0)}</td>'
            f'<td>{_num(parent_billable + child_billable, 0)}</td>'
            f'<td>{_num(record.metrics.cost_cny, 4)}</td>'
            f'<td>{_num(score.available_weight if score else None, 1)}</td>'
            f'<td>{_esc(run_status_cn(score))}</td>'
            f'<td class="left">{_esc(_truncate(record.metrics.status, 18))}</td></tr>'
        )
    blocks.append(_section_head(
        "Per-run measurements",
        "逐次运行计量",
        "每一行是一次「题目 × 平台」运行。父/子 Token 分开列；可计费 Token=Fresh 输入+输出，"
        "不含缓存命中。有效权重即该次运行实际可评分的权重和（满分 100）。",
    ))
    blocks.append(
        '<div class="scroll"><table class="grid compact"><thead><tr>'
        "<th>题目</th><th>平台</th><th>耗时(s)</th><th>工具调用</th>"
        "<th>父原始输入</th><th>父缓存</th><th>父Fresh</th><th>父输出</th><th>父可计费</th>"
        "<th>子输出</th><th>子可计费</th><th>全部可计费</th><th>成本(CNY)</th>"
        "<th>有效权重</th><th>状态</th><th>跑批状态</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
    )
    return "".join(blocks)


def _layer_status_block(status) -> str:
    """各层门禁状态（方案 §16）。缺哪层就写"未产出"，不写 0 分。"""
    admission = (status or {}).get("layer3a") or {}
    process = (status or {}).get("layer2") or {}
    validity = (status or {}).get("layer3b") or {}
    release = validity.get("release") or {}

    if not process:
        process_value = "未产出"
        process_note = "未产出"
    else:
        ready = int(process.get("process_contract_scoring_ready") or 0)
        tasks = int(process.get("process_contract_tasks") or 0)
        process_value = (f"效率 {process.get('scored_efficiency', 0)} / {process.get('runs', 0)}"
                         f"；功能路径 T/P 可评分 {ready} / {tasks}")
        if process.get("process_contract_available"):
            process_note = "过程合同已冻结（必要工具），功能路径 T/P 具备出分条件"
        elif process.get("process_contract_compiled"):
            labels = process.get("process_contract_blocked_labels") or []
            names = "、".join(str(b.get("name_cn") or b.get("item")) for b in labels[:3])
            more = f" 等 {len(labels)} 项" if len(labels) > 3 else ""
            # 「未冻结」与「未编译」是两件事：前者是资产缺列，后者是压根没跑 compile。
            process_note = (f"过程合同已编译但缺项（{names}{more}）："
                            "功能路径记 UNKNOWN，不折 0")
        else:
            process_note = "过程合同未编译：功能路径记 UNKNOWN，不折 0"
        deferred = process.get("process_contract_deferred") or {}
        if deferred:
            process_note += f"；本轮暂缓 {len(deferred)} 项（不挡出分）"
        process_note += "；失败恢复改由 Judge 承担"
        if process.get("efficiency_rankable") is False:
            process_note += "；效率分不可跨平台排名"

    rows = [
        ("Layer 3A 评分前准入",
         str(admission.get("batch_readiness") or "未产出") if admission else "未产出",
         (f"允许正式评分 = {admission.get('allows_formal_scoring')}"
          f"；允许内部试评 = {admission.get('allows_internal_trial')}")
         if admission else "未产出"),
        ("Layer 2 过程质量",
         process_value,
         process_note),
        ("Layer 3B 评分可信性",
         str(validity.get("overall") or "未产出") if validity else "未产出",
         ("关键族未过 " + "、".join(validity.get("critical_not_valid") or []))
         if validity and validity.get("critical_not_valid")
         else ("关键族全部 VALID" if validity else "未产出")),
        ("发布门禁", str(release.get("status") or "未产出"),
         str(release.get("degrade_note") or "")),
    ]
    body = "".join(
        f'<tr><th class="row">{_esc(label)}</th><td class="left">{_esc(value)}</td>'
        f'<td class="left">{_esc(note)}</td></tr>'
        for label, value, note in rows
    )
    blocks = [
        _section_head(
            "Validity gate",
            "评测有效性门禁（方案 §16）",
            "质量结论只有在这些门禁同时成立时才能正式发布；未通过时并列保留两套视角"
            "并明确限制，不用过程或相对名次去补绝对分。读表时注意两组**不同性质**的状态："
            "检查器的 FAIL 说的是这份评测资产有问题，**不等于** Agent 得了低分；"
            "HOLD 是评分采信状态，**不等于**该指标得零分。",
        ),
        '<div class="scroll"><table class="grid compact"><thead><tr>'
        "<th>层级</th><th>状态</th><th>说明</th>"
        f"</tr></thead><tbody>{body}</tbody></table></div>",
    ]
    conditions = release.get("conditions") or []
    if conditions:
        cells = "".join(
            f'<tr><th class="row">{_esc(str(c.get("label") or c.get("key")))}</th>'
            f'<td class="left">{"成立" if c.get("ok") else "未成立"}</td>'
            f'<td class="left">{_esc(_truncate(c.get("evidence"), 160))}</td></tr>'
            for c in conditions
        )
        blocks.append(
            '<div class="scroll"><table class="grid compact"><thead><tr>'
            "<th>发布条件</th><th>是否成立</th><th>证据</th>"
            f"</tr></thead><tbody>{cells}</tbody></table></div>"
        )
    return "".join(blocks)


def _dim_cn(metric_id: str) -> str:
    """维度中文名。Planning 不是维度（§12.5），单列一个名字免得打出裸 id。"""
    if metric_id == "L2_PLANNING":
        return "规划诊断（非维度）"
    return config.DIMENSION_CN.get(metric_id, metric_id)


def _process_contract_block(status, results: EvalResults | None = None) -> str:
    """§12.1 过程合同就绪度 + Trace 采集覆盖（方案第五节 / 第七节第 2 步）。

    「功能路径／失败恢复为什么不出分」有两个互相独立的原因：合同项没冻结，或者
    采集字段没采到。分开列是因为要补的动作完全不同（补资产 vs 改采集），而报告
    过去只能给一句「过程合同未冻结」，读者无法判断该动哪一边。**UNKNOWN 不等于
    0 分**，它表示这批数据不足以判。
    """
    process = (status or {}).get("layer2") or {}
    if not process:
        return ""
    blocks: list[str] = [_section_head(
        "Layer 2 contract",
        "过程合同就绪度与 Trace 采集覆盖",
        "T（工具与参数）／P（必要结果节点）／V（必要验证动作）／R（可恢复异常）都要求"
        "一份运行前冻结的合同才有权威分子分母；缺项时这几维记 UNKNOWN 并在此列明，"
        "既不折 0 也不当作完成。",
    )]

    if not process.get("process_contract_compiled"):
        blocks.append(
            '<p class="qual-note">未找到过程合同文件'
            "（<code>03_compiled_assets/process_contract.json</code>）："
            "先执行 <code>compile</code> 生成，再执行 <code>process</code>。"
            "在此之前功能路径与失败恢复只能记 UNKNOWN。</p>"
        )
    else:
        chips = "".join([
            _chip(f"合同题数 {int(process.get('process_contract_tasks') or 0)}"),
            _chip(f"功能路径 T/P 可评分 "
                  f"{int(process.get('process_contract_scoring_ready') or 0)}"),
            _chip(f"效率可比被排除 {int(process.get('efficiency_excluded_tasks') or 0)}"),
            _chip("效率分可跨平台排名" if process.get("efficiency_rankable")
                  else "效率分不可跨平台排名"),
        ])
        blocks.append(f'<div class="chips">{chips}</div>')
        if results is not None:
            kept_tasks = len({record.task_id for record in results.records})
            contract_tasks = int(process.get("process_contract_tasks") or 0)
            if kept_tasks and contract_tasks and contract_tasks != kept_tasks:
                blocks.append(
                    f'<p class="qual-note">过程合同与采集字段审计按原始题集（{contract_tasks} 题）'
                    f"统计；本版报告采用其中 {kept_tasks} 题 / {len(results.records)} 条运行，"
                    "两组条数不能直接相减。</p>"
                )
        blocked = process.get("process_contract_blocked_labels") or []
        if blocked:
            cells = "".join(
                f'<tr><th class="row">{_esc(str(b.get("name_cn") or b.get("item")))}</th>'
                f'<td>{int(b.get("tasks") or 0)}</td>'
                f'<td class="left">{_esc("、".join(b.get("evidence_fields") or []))}</td>'
                f'<td class="left">{_esc(_truncate(b.get("requirement"), 120))}</td></tr>'
                for b in blocked
            )
            blocks.append(
                '<div class="scroll"><table class="grid compact"><thead><tr>'
                "<th>仍缺的合同项</th><th>缺的题数</th><th>需补采集字段</th><th>§12.1 要求</th>"
                f"</tr></thead><tbody>{cells}</tbody></table></div>"
            )
        elif int(process.get("process_contract_scoring_ready") or 0):
            blocks.append('<p class="qual-note">功能路径 T/P 的关键合同项（必要工具）已齐全，'
                          '具备出分条件；失败恢复本轮改由 Judge 承担。</p>')

    audit = process.get("trace_field_audit") or {}
    fields = list(audit.get("fields") or [])
    if fields:
        coverage = audit.get("coverage_by_priority") or {}
        if coverage:
            blocks.append('<div class="chips">' + "".join(
                _chip(f"{priority} 字段覆盖 {coverage[priority] * 100:.1f}%")
                for priority in ("P0", "P1", "P2") if priority in coverage
            ) + "</div>")
        rows = "".join(
            f'<tr><th class="row">{_esc(str(f.get("field")))}</th>'
            f'<td>{_esc(str(f.get("priority")))}</td>'
            f'<td>{float(f.get("coverage") or 0) * 100:.1f}%</td>'
            f'<td>{int(f.get("present_runs") or 0)}/{int(f.get("total_runs") or 0)}</td>'
            f'<td class="left">{_esc("、".join(_dim_cn(d) for d in (f.get("blocks") or [])))}</td>'
            f'<td class="left">{_esc(_truncate(f.get("purpose"), 40))}</td></tr>'
            for f in sorted(fields, key=lambda row: (row.get("coverage", 1.0),
                                                     str(row.get("field"))))
        )
        blocks.append(
            '<div class="scroll"><table class="grid compact"><thead><tr>'
            "<th>采集字段</th><th>优先级</th><th>覆盖率</th><th>采到 / 总条数</th>"
            "<th>缺它挡住</th><th>用途</th>"
            f"</tr></thead><tbody>{rows}</tbody></table></div>"
        )
        blocked_dims = audit.get("blocked_dimensions") or {}
        if blocked_dims:
            blocks.append(
                '<p class="qual-note">缺字段挡住的维度：' + _esc("、".join(
                    f"{_dim_cn(dim)} {int(count)} 条"
                    for dim, count in sorted(blocked_dims.items())
                )) + "。这是**采集事实**，不等于 Agent 没做该动作；要补的是采集，不是分。</p>"
            )
    return "".join(blocks)


def _accept_mark(value) -> str:
    """最低交付线三态：达标 / 未达标 / 未决。**不把未决读成未达标**（§10.6）。"""
    if value is True:
        return "✅"
    if value is False:
        return "❌"
    return "❔"


def _listwise_view(results: EvalResults, order: Sequence[str]) -> str:
    view = results.listwise or {}
    blocks: list[str] = [_section_head(
        "05 / Listwise comparison",
        "四个平台一次对比（Layer 1B）",
        "把同一道题的四份交付匿名并排交给同一批判委，只问相对关系；本页把逐题关系"
        "累加成平台级计数。它是对绝对分的第二评价视角，不是第三套分数。",
    )]

    if not view:
        blocks.append(
            '<p class="qual-note">本批没有可用的 Layer 1B 比较产物'
            "（<code>05_evaluation/layer1b_comparison.json</code> 缺失或为空），"
            "相对视角缺位。下面只并列各层门禁状态，绝对分不受影响。</p>"
        )
        blocks.append(
            '<p class="qual-note">本批没有相对比较产物，但各层门禁（Layer 2 过程质量、'
            'Layer 3 评测有效性）已独立成页，见顶部对应标签页。</p>'
        )
        return "".join(blocks)

    counts = view.get("counts") or {}
    groups = int(counts.get("groups") or 0)
    decided = int(counts.get("decided_groups") or 0)
    judge_count = int(view.get("judge_count") or 0)
    chips = "".join([
        _chip(f"比较组 {groups}"),
        _chip(f"形成结论 {decided}"),
        _chip(f"冲突 {counts.get('conflicted_groups', 0)}"),
        _chip(f"未决 {counts.get('unresolved_groups', 0)}"),
        _chip(f"被阻断候选 {counts.get('excluded_candidates', 0)}"),
        _chip(f"评委 {view.get('judge_mode') or '—'}"),
    ])
    blocks.append(f'<div class="chips">{chips}</div>')
    if judge_count == 1:
        # 占位 Judge 的 ``judge_mode`` 本身带一层括号，直接塞进来会变成
        # 「（占位 Judge（结果不可发布））」；mock 只用于先看版式，这里简写。
        _mode = str(view.get("judge_mode") or "").strip()
        who = "占位 Judge" if "占位" in _mode else (_mode or "单评委")
        blocks.append(
            '<p class="qual-note">本批 Layer 1B 为<b>单评委比较</b>：只调用一位评委'
            f"（{_esc(who)}），没有第二位评委交叉核验。"
            "single_judge 组直接采信该评委的相对关系；"
            "它仍然只产出次序、不产生分数，也不进入任何加权总分。</p>"
        )
    if decided < groups:
        blocks.append(
            f'<p class="qual-note">注意：{groups} 个比较组里只有 {decided} 组形成结论，'
            f"其余 {groups - decided} 组停在冲突 / 未决，那部分不下结论、不写进最优次数。"
            "所以下面的平台名次建立在部分比较组上，"
            "不能当作整批的稳定排序。</p>"
        )

    # ---- 平台级计数（计数，不计分） ----
    board_rows = []
    for entry in view.get("scoreboard") or []:
        name = str(entry.get("harness") or "")
        minimum = (f"{entry.get('meets_minimum', 0)} / {entry.get('below_minimum', 0)}"
                   f" / {entry.get('undecided_minimum', 0)}")
        board_rows.append(
            f'<tr><th class="row" style="color:{harness_colour(name, order)}">{_esc(name)}</th>'
            f'<td>{_esc(entry.get("rank"))}</td>'
            f'<td>{_esc(entry.get("top"))}</td>'
            f'<td>{_esc(minimum)}</td>'
            f'<td>{_esc(entry.get("excluded", 0))}</td>'
            f'<td>{_esc(entry.get("compared", 0))}</td></tr>'
        )
    blocks.append(_section_head(
        "Scoreboard",
        "平台级计数",
        "同题最优＝形成结论的评委把该平台放进最优组的次数（并列时计入多家，故合计可超过比较组数）。"
        "名次由计数推出，不折算成分（§10.6）。",
    ))
    blocks.append(
        '<div class="scroll"><table class="grid compact"><thead><tr>'
        "<th>平台</th><th>名次</th><th>同题最优</th>"
        "<th>达标/未达标/未决</th><th>被阻断</th><th>参与组数</th>"
        f"</tr></thead><tbody>{''.join(board_rows)}</tbody></table></div>"
    )

    # 「两两胜负矩阵」按用户要求整块移除：平台级计数里的「两两胜-负」一列
    # （见上面的 Scoreboard）已经把同一批关系压成了两个数，矩阵只是把它摊开，
    # 占了半屏而不增加信息。关系本身仍在 Layer 1B 产物里，没有丢。

    # ---- 逐题结论 ----
    task_rows = []
    for question in view.get("questions") or []:
        best = question.get("best") or []
        if question.get("order"):
            verdict = " &gt; ".join("+".join(grp) for grp in question["order"])
        elif best:
            verdict = "+".join(best)
        else:
            verdict = "不下结论"
        accept = {a.get("harness"): a.get("meets_minimum")
                  for a in question.get("acceptability") or []}
        accept_txt = "、".join(
            f"{name}{_accept_mark(accept.get(name))}"
            for name in order if name in accept
        ) or "—"
        excluded = question.get("excluded") or []
        excluded_txt = "、".join(str(item.get("harness")) for item in excluded) or "—"
        task_rows.append(
            f'<tr><th class="row">{_esc(question.get("task_id"))}</th>'
            f'<td class="left">{verdict}</td>'
            f'<td>{_esc(len(question.get("unresolved") or []))}</td>'
            f'<td class="left">{_esc(accept_txt)}</td>'
            f'<td class="left">{_esc(excluded_txt)}</td>'
            f'<td class="left">{_esc(question.get("alignment_cn"))}</td></tr>'
        )
    blocks.append(_section_head(
        "Per question",
        "逐题相对结论",
        "结论列由优到劣；未决关系单列计数——没比出先后不等于并列（§10.6）。",
    ))
    blocks.append(
        '<div class="scroll"><table class="grid compact"><thead><tr>'
        "<th>题目</th><th>相对结论</th><th>未决关系</th><th>最低交付线</th>"
        "<th>被阻断候选</th><th>一致性</th>"
        f"</tr></thead><tbody>{''.join(task_rows)}</tbody></table></div>"
    )

    # 相对名次与绝对分的第一名一致吗？不一致就是方案 §11 要处理的信号，必须写出来：
    # 两份结论各按自己的口径成立，报告并列保留，绝不在这里取平均或改分。
    leader = str((view.get("scoreboard") or [{}])[0].get("harness") or "")
    absolute = next((str(row.get("平台")) for row in summary_rows(results, "P1")
                     if row.get("排名") == 1), "")
    if leader and absolute and leader != absolute:
        blocks.append(
            f'<p class="qual-note">相对视角的第一名（{_esc(leader)}）与审阅一绝对分的第一名'
            f"（{_esc(absolute)}）不同。这不是取平均能解决的问题：两套结论各按自己的口径成立，"
            "报告并列保留；差异交给 Layer 1C 的一致性复核与人工裁决（§11），这里不改分。</p>"
        )
    elif leader and absolute:
        blocks.append(
            f'<p class="qual-note">相对视角与审阅一绝对分的第一名一致（{_esc(leader)}）。'
            "两个视角互相印证，但这不构成把相对名次折算成分的理由（§10.6）。</p>"
        )

    notes = view.get("notes") or []
    if notes:
        blocks.append(
            '<ul class="notes">' + "".join(f"<li>{_esc(n)}</li>" for n in notes) + "</ul>"
        )

    blocks.append(
        '<p class="qual-note">各层门禁（Layer 2 过程质量、Layer 3 评测有效性）已独立成页：'
        '见顶部「过程质量」与「评测有效性」两个标签页。</p>'
    )
    return "".join(blocks)

#: Layer 2 / Layer 3 的状态词。与 Layer 1 的评分状态同源，但多了检查器自己的
#: PASS/FAIL/VALID/HOLD 语汇。**不把 HOLD/UNKNOWN 说成 0 分**（§12.6、§14.2）。
_VALIDITY_STATUS_CN = {
    "PASS": "通过",
    "FAIL": "未通过（资产/流程问题，≠平台低分）",
    "UNKNOWN": "未知（记 HOLD，不折 0）",
    "N/A": "不适用",
    "PARTIAL": "部分（按可算项加权）",
    "HOLD": "HOLD（证据不足，不折 0）",
    "READY": "就绪",
    "VALID": "有效",
    "INVALID": "无效",
}


def _status_cn(value: Any) -> str:
    if value is None or value == "":
        return "—"
    text = str(value)
    return _VALIDITY_STATUS_CN.get(text, STATUS_CN.get(text, text))


def _cell_score(value: Any) -> str:
    return _esc(_num(value, 2))


def _official_index(results: EvalResults, perspective: str) -> dict[tuple[str, str], Any]:
    """``(run_id, metric_id) -> DimensionScore``：该视角下的正式分口径。

    与 Excel 17 表同源（``report_excel._official_dimension_index``）。两边各写一份
    是因为报告模块互不 import；判据只有一句"取该视角的维度分"，抄错的概率低于
    为了复用而把两个渲染器耦在一起。
    """
    index: dict[tuple[str, str], Any] = {}
    for record in results.records:
        score = record.score_for(perspective)
        if score is None:
            continue
        for dimension in score.dimensions:
            index[(record.run_id, dimension.dimension)] = dimension
    return index


def _blend_cell(row: Any, fallback: Any = None) -> str:
    """单个视角的 L2 合成式；缺该视角的维度时明确写「未编译」。

    ``fallback`` 只补 **Judge/过程分两条输入**，不补最终分与来源：P2 政策排除
    效率时，最终结论仍是「排除」，但 Judge 与过程分照样该显示出来。
    """
    if row is None:
        return "本题未编译该维度"
    judge = getattr(row, "judge_consensus", None)
    process = getattr(row, "process_score", None)
    if fallback is not None:
        if judge is None:
            judge = getattr(fallback, "judge_consensus", None)
        if process is None:
            process = getattr(fallback, "process_score", None)
    return L2R.blend_text(
        judge=judge,
        process=process,
        final=getattr(row, "final_score", None),
        source=getattr(row, "final_source", ""),
    )


def _official_verdict(p1: Any, p2: Any) -> str:
    """「是否计入正式分」——**按视角分别回答**。

    两个视角的归一化政策不同（P2 排除效率），一行里写一个"是"会让读者以为
    效率分在两个视角都进了总分。所以只要两边不一致，就把各视角的结论都写出来。
    """
    ok = {
        "P1": getattr(p1, "final_score", None) is not None,
        "P2": getattr(p2, "final_score", None) is not None,
    }
    if ok["P1"] and ok["P2"]:
        return "是（P1/P2）"
    if ok["P1"] or ok["P2"]:
        yes, no = ("P1", "P2") if ok["P1"] else ("P2", "P1")
        row = p1 if no == "P1" else p2
        status = _status_cn(getattr(row, "score_status", "")) if row is not None else ""
        return f"是（{yes}）／否（{no}：{status or '未出分'}）"
    for row in (p1, p2):
        if row is not None:
            status = _status_cn(row.score_status)
            return f"否：{status}" if status else "否：未出分"
    return "否：本题未编译该维度"


def _bool_cn(value: Any) -> str:
    """True/False -> 是/否；缺字段写「—」。

    不能写成 ``value or "—"``：``False`` 是假值，会被吞成「—」，于是
    「本批效率不可跨平台排名」在页面上看起来像"这一格没数据"。
    """
    if value is None:
        return "—"
    if isinstance(value, str):
        return value
    return "是" if value else "否"


def _overall_note(run: dict[str, Any]) -> str:
    """总评分为什么留白（§12.6：三维未全部可评分就不合成总分）。"""
    if run.get("overall_score_0_100") is not None:
        return "已生成"
    for note in run.get("notes") or []:
        text = str(note)
        if "不生成总分" in text:
            return _truncate(text, 110)
    return "未生成：维度未全部可评分（§12.6），分项并列展示、不合成总分"


def _cell_coverage(value: Any) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value) * 100:.0f}%"
    except (TypeError, ValueError):
        return _esc(value)


def _hardgate_side_reason(finding, judge_id: str) -> str:
    """主/辅裁判各自的 HardGate 理由。**不返回空串**，与 Excel 同一口径：
    未提出也是一条结论，留空会被读成"漏了数据"。"""
    text = str((getattr(finding, "judge_reasons", None) or {}).get(judge_id) or "").strip()
    if text:
        return text
    proposed = list(getattr(finding, "proposed_by", None) or [])
    if proposed and judge_id not in proposed:
        return f"未提出该候选（判定不触发「{finding.label}」）"
    return str(finding.reason or "").strip()


def _failure_view(results: EvalResults, order: Sequence[str]) -> str:
    """首次失败与恢复（用户第 3 项）。视角无关：失败序列与视角无关，两个视角同表。"""
    rank = {name: index for index, name in enumerate(order)}
    rows: list[tuple] = []
    for record in results.records:
        score = record.score_for("P1") or record.score_for("P2")
        profile = dict(record.failure_profile
                       or (score.failure_profile if score else None) or {})
        if not profile:
            continue
        first = profile.get("first_failure") or {}
        if not first:
            continue
        rows.append((rank.get(record.harness, 99), record.task_id, record.run_id,
                     record.harness, profile, score))
    rows.sort()
    head = _section_head(
        "06b / First-failure recovery",
        "首次失败与重试（确定性，含扣分）",
        "跑 trace 时第一次调用失败、之后第几次才成功，是**序列事实**，由 "
        "runlog 的工具调用顺序算出，不经过评委判断。它按档位下调该次运行的正式分"
        "（档位表属未审批缺省值，理由会写在每一行里）；Trace 可见性不足时不下判断"
        "、不扣分——不可观测不等于没失败。",
    )
    if not rows:
        return head + '<p class="qual-note">本批没有记录到首次失败（或 runlog 未采集'                      '工具调用序列）。</p>'
    cells = []
    for _rank, task_id, _run_id, harness, profile, score in rows:
        first = profile.get("first_failure") or {}
        attempts = profile.get("attempts_to_success")
        if profile.get("recovered"):
            recovery = f"第 {attempts} 次同工具调用成功"
        else:
            recovery = "未恢复"
        points = (score.process_penalty if score else 0) or 0
        cells.append(
            f'<tr><th class="row">{_esc(task_id)}</th>'
            f'<td style="color:{harness_colour(harness, order)}">{_esc(harness)}</td>'
            f'<td>{_esc(first.get("index"))}</td>'
            f'<td class="left">{_esc(first.get("tool") or "—")}</td>'
            f'<td class="left">{_esc(_truncate(first.get("error") or first.get("status"), 90))}</td>'
            f'<td>{_esc(recovery)}</td>'
            f'<td>{"−" + _num(points, 1) if points else "—"}</td>'
            f'<td>{int(profile.get("failed_call_count") or 0)}'
            f'{" / 子 " + str(int(profile.get("subagent_failed_call_count") or 0)) if profile.get("subagent_failed_call_count") else ""}</td>'
            '</tr>'
        )
    return (head
            + f'<div class="chips">{_chip(f"首次失败 {len(rows)} 条")}'
            + _chip("扣分档位：未审批缺省值") + "</div>"
            + '<div class="scroll"><table class="grid compact"><thead><tr>'
            "<th>题目</th><th>平台</th><th>第几次调用</th><th>失败工具</th><th>错误/状态</th>"
            "<th>恢复情况</th><th>过程扣分</th><th>失败调用数</th>"
            f"</tr></thead><tbody>{''.join(cells)}</tbody></table></div>")


def _rerun_view(results: EvalResults, order: Sequence[str]) -> str:
    """整题重发记录（2026-10-20）：哪些格重跑过、为什么、补回来没有、多花了多久。

    与「首次失败」刻意分开：那是**同一次执行内部**工具调用的瞬时故障，重试不改变
    这一格算不算跑完；这里是**整道题重发**，它会同时进 Layer 2 的恢复信用（R）与
    效率分母（多烧的墙钟）。两件事混在一张表里，读者就分不清「网关抖了一下」和
    「这一题根本没交东西」。

    没有重发过就不出这一节——零行表格会被读成「重跑了但没记录」。
    """
    rank = {name: index for index, name in enumerate(order)}
    rows: list[tuple] = []
    for record in results.records:
        info = dict(record.failure_profile or {}).get("rerun")
        if not isinstance(info, dict) or not info:
            continue
        rows.append((rank.get(record.harness, 99), record.task_id, record.harness, info))
    if not rows:
        return ""
    rows.sort()

    cells = []
    recovered = 0
    for _rank, task_id, harness, info in rows:
        action = str(info.get("action") or "")
        if info.get("recovered"):
            recovered += 1
            verdict = "已补回"
        elif action == "kept_original":
            verdict = "保留原结果"
        else:
            verdict = "未补回"
        reason = str(info.get("first_reason") or info.get("first_health") or "")
        cells.append(
            f'<tr><th class="row">{_esc(task_id)}</th>'
            f'<td style="color:{harness_colour(harness, order)}">{_esc(harness)}</td>'
            f'<td>{int(info.get("rerun_count") or 0)}</td>'
            f'<td class="left">{_esc(_truncate(reason, 90))}</td>'
            f'<td>{_esc(verdict)}</td>'
            f'<td>{_num(info.get("extra_seconds"), 1) if info.get("extra_seconds") else "—"}</td>'
            f'<td class="left">{_esc("、".join(info.get("group_with") or []))}</td>'
            "</tr>"
        )
    head = _section_head(
        "06c / Whole-question re-run",
        "整题重发（补跑记录）",
        "触发条件是「这一格的东西不足以支撑后续评分」——超时但产物完整的格子**不会**"
        "出现在这里，它按现状收口。重发时同题所有平台一起再跑一遍，避免补回来的答案"
        "落在另一条时间线上。补跑记录同时进 Layer 2：「失败恢复」的 R 按补跑第几次"
        "才可用给信用（档位属未审批缺省值），「执行效率」把多烧的墙钟并进分母。",
    )
    return (head
            + f'<div class="chips">{_chip(f"重发 {len(rows)} 格")}'
            + _chip(f"补回 {recovered} 格")
            + _chip("恢复信用档位：未审批缺省值") + "</div>"
            + '<div class="scroll"><table class="grid compact"><thead><tr>'
            "<th>题目</th><th>平台</th><th>补跑次数</th><th>触发原因</th>"
            "<th>补跑后</th><th>额外耗时(秒)</th><th>同题一起重发</th>"
            f"</tr></thead><tbody>{''.join(cells)}</tbody></table></div>")


def _efficiency_formula_text() -> str:
    """效率分公式文本，**按配置现场生成**。

    写死 ``0.4E_lat+0.3E_tok+0.3E_cost`` 会在改权重后立刻变成「按新权算钱、用旧权
    解释算法」——2026-10-26 把 Cost 权重降为 0 时正好会踩这个坑。
    """
    w = config.LAYER2_EFFICIENCY_SUBWEIGHTS
    terms = [f"{w[k]:.2f}{sym}" for k, sym in
             (("latency", "E_lat"), ("tokens", "E_tok"), ("cost", "E_cost"))
             if float(w.get(k) or 0) > 0]
    return "5×(" + "+".join(terms) + ")"


def _layer2_view(results: EvalResults, order: Sequence[str]) -> str:
    """Layer 2 过程质量（方案 §12）：三维分与 Planning 条件诊断，UNKNOWN 不折 0。"""
    detail = dict((results.layer_status or {}).get("layer2_detail") or {})
    blocks: list[str] = [_section_head(
        "06 / Layer 2 process quality",
        "过程质量：功能路径 · 失败恢复 · 执行效率",
        "Layer 2 只评价可观测执行过程，不评价隐藏思维，也不因为最终答案好就推定过程好"
        "（§12）。关键证据缺失时维度记 HOLD/UNKNOWN 并留白——UNKNOWN 是「不足以判」，"
        "不是 0 分。",
    )]
    if not detail:
        blocks.append(
            '<p class="qual-note">本批未产出 Layer 2 过程质量明细'
            "（<code>05_evaluation/layer2_process_quality.json</code> 缺失）。"
            "先执行 <code>compile</code> 生成过程合同，再执行 <code>process</code>。</p>"
        )
        # 首次失败明细不依赖 Layer 2 产物（它直接来自 runlog 的调用序列），所以
        # 即使过程质量明细缺失也要照常给出——把一张能出的表跟着另一张缺失的表
        # 一起藏掉，是这次修复要避免的那类问题。
        blocks.append(_failure_view(results, order))
        blocks.append(_rerun_view(results, order))
        return "".join(blocks)

    runs = detail.get("results") or []
    # 与 Excel 17 表同一口径：``layer2_process_quality.json`` 可能是上一轮留下的，
    # 只列当前这批评分记录，避免把别的题的过程分印进本报告。
    current_ids = {str(record.run_id) for record in results.records}
    stale = 0
    if current_ids:
        kept = [run for run in runs if str(run.get("run_id")) in current_ids]
        stale = len(runs) - len(kept)
        runs = kept
    chips = "".join([
        _chip(f"运行 {len(runs)} 条"),
        _chip("过程合同已冻结" if detail.get("process_contract_available")
              else "过程合同已编译·仍缺项" if detail.get("process_contract_compiled")
              else "过程合同未编译"),
        _chip(f"功能路径 T/P 可评分 {int(detail.get('process_contract_scoring_ready') or 0)}"
              f" / {int(detail.get('process_contract_tasks') or 0)}"),
        _chip("效率分可跨平台排名" if detail.get("efficiency_rankable")
              else "效率分不可跨平台排名"),
        _chip(f"权重来源 {detail.get('weights_provenance') or '—'}"),
    ])
    blocks.append(f'<div class="chips">{chips}</div>')
    if stale:
        blocks.append(
            f'<p class="qual-note">Layer 2 明细里有 {stale} 条记录不属于本批评分，'
            "已隐藏；本页只展示当前结果集覆盖的运行。若本批已评分运行未被过程明细"
            "覆盖，其 L2 三维按 Judge 共识代理计分（<code>judge_proxy</code>），"
            "不补零、不折 0。</p>"
        )

    # 同一个 ``metric_id`` 在两处出现：Layer 1A（进正式分）与 Layer 2（过程引擎）。
    # 不并排展示时，读者只会看到"这里空着、04 表那里有分"，然后把口径差异当成
    # 数据缺失。所以下面三列（权重 / 正式分 / 是否计入）与本表的维度分同排。
    official = {key: _official_index(results, key) for key in ("P1", "P2")}
    both = only_process = only_official = neither = 0
    for run in runs:
        run_id = str(run.get("run_id") or "")
        for dim in run.get("dimensions") or []:
            metric_id = str(dim.get("metric_id") or "")
            has_process = dim.get("score_0_5") is not None
            has_official = any(
                getattr(official[key].get((run_id, metric_id)), "final_score", None) is not None
                for key in ("P1", "P2")
            )
            if has_process and has_official:
                both += 1
            elif has_process:
                only_process += 1
            elif has_official:
                only_official += 1
            else:
                neither += 1
    if runs:
        blocks.append(
            '<p class="qual-note">每个 run×维度只给<b>三个数</b>：'
            "<b>Judge 共识</b>（J1/J2 共识后的一条分）、<b>过程分</b>（按 §12.2—§12.4 "
            "公式代入算出）、<b>最终分</b>（前两者按逐维度权重合成："
            + "、".join(f"{config.DIMENSION_CN.get(k, k)} {v[0]:.0%}/{v[1]:.0%}"
                        for k, v in config.LAYER2_BLEND_BY_METRIC.items()) + "）。"
            "过程分不是第二个并列分数，它是最终分的一条输入。"
            f"本批 {both} 个 run×维度两边都有分；只有过程分 {only_process} 个；"
            f"只有 Judge 分（过程合同不足以出分，按代理分计入）{only_official} 个；"
            f"两边都没有 {neither} 个。公式代入、合成算式与加权贡献不在这里铺开，"
            "见 Excel「18_Layer2过程质量」。</p>"
        )

    rank = {name: index for index, name in enumerate(order)}

    def _by_platform(item: Any) -> tuple:
        return (rank.get(str(item.get("harness")), 99),
                str(item.get("task_id")), str(item.get("run_id")))

    cells = []
    for run in sorted(runs, key=_by_platform):
        name = str(run.get("harness") or "")
        run_id = str(run.get("run_id") or "")
        for dim in run.get("dimensions") or []:
            metric_id = str(dim.get("metric_id") or "")
            p1 = official["P1"].get((run_id, metric_id))
            p2 = official["P2"].get((run_id, metric_id))
            weight = getattr(p1, "weight", None) if p1 is not None else None
            judge_row = p1 if getattr(p1, "judge_consensus", None) is not None else p2
            judge = getattr(judge_row, "judge_consensus", None)
            final1 = _cell_score(getattr(p1, "final_score", None))
            final2 = _cell_score(getattr(p2, "final_score", None))
            final_cell = final1 if final1 == final2 else f"P1：{final1}；P2：{final2}"
            note = _truncate(getattr(p1, "note", "") or getattr(p2, "note", ""), 120)
            cells.append(
                f'<tr><th class="row" style="color:{harness_colour(name, order)}">{_esc(name)}</th>'
                f'<td>{_esc(run.get("task_id"))}</td>'
                f'<td class="left">{_esc(metric_id)}<br>'
                f'<span class="muted">{_esc(dim.get("metric_cn") or _dim_cn(metric_id))}</span></td>'
                f'<td>{_esc(_status_cn(dim.get("status")))}</td>'
                f'<td>{_cell_score(judge)}</td>'
                f'<td>{_cell_score(dim.get("score_0_5"))}</td>'
                f'<td>{_esc(final_cell)}</td>'
                f'<td>{_num(weight, 0) if weight is not None else "—"}</td>'
                f'<td class="left">{_esc(note)}</td></tr>'
            )
    blocks.append(_section_head(
        "Dimension scores",
        "逐运行 · 过程维度分",
        "功能路径 S=5×(0.40T+0.60P)（T=工具调用成功率、P=必要工具命中率）、"
        "失败恢复本轮由 Judge 承担（自动 V/R 公式暂缓）、"
        f"执行效率 S={_efficiency_formula_text()}（§12.2—§12.4）；"
        f"最终分 = Judge 共识与过程公式分按 "
        f"{config.LAYER2_BLEND_JUDGE:.0%}/{config.LAYER2_BLEND_PROCESS:.0%} 合成。"
        "任一格留白＝该来源 UNKNOWN/HOLD，不折 0。"
        "公式代入、合成算式、加权贡献、总评分与采集就绪等列**不在这里铺开**"
        "（用户第 4 项：这一页只留能一眼读完的三个数），逐格明细见 "
        "Excel「18_Layer2过程质量」。",
    ))
    blocks.append(
        '<div class="scroll"><table class="grid compact"><thead><tr>'
        "<th>平台</th><th>题目</th><th>维度</th><th>状态</th>"
        "<th>Judge 分</th><th>公式分</th><th>最终分</th><th>权重</th><th>判据说明</th>"
        f"</tr></thead><tbody>{''.join(cells)}</tbody></table></div>"
    )

    # 「Planning 条件诊断」按用户要求整块移除（非维度、不计分，放进来只是噪音）。
    # 逐运行的 Planning 诊断仍留在 Excel「18_Layer2过程质量」的 L2_PLANNING 行，
    # 需要时去那里查，不在这里重复一遍。

    blocks.append(_failure_view(results, order))
    blocks.append(_rerun_view(results, order))
    blocks.append(_process_contract_block(results.layer_status, results))
    return "".join(blocks)


def _manual_sheet_table(rows: list[list[str]]) -> str:
    """把人工定稿工作表的 行列 原样渲染成表格（首行为表头）。"""
    if not rows:
        return ""
    head, body = rows[0], rows[1:]
    th = "".join(f"<th>{_esc(cell)}</th>" for cell in head)
    trs = "".join(
        "<tr>" + "".join(f'<td class="left">{_esc(cell)}</td>' for cell in row) + "</tr>"
        for row in body
        if any(str(cell).strip() for cell in row)
    )
    return (
        '<div class="scroll"><table class="grid compact"><thead><tr>'
        f"{th}</tr></thead><tbody>{trs}</tbody></table></div>"
    )


def _manual_layer3_view(manual: dict[str, list[list[str]]]) -> str:
    """Layer 3 页：以人工定稿工作簿 23 / 21 / 22 页为准。

    自动检查器产物生成于定稿之前，准入与门禁结论已被逐条改写；继续展示旧
    JSON 会在同一份报告里给出两套相反的结论（BLOCKED vs PARTIAL_MANUAL、
    INVALID vs HOLD、136 条待裁决 vs 已全部关闭）。这里只呈现定稿原文。
    """
    blocks: list[str] = [_section_head(
        "07 / Layer 3 evaluation validity",
        "评测有效性：以人工定稿为准",
        "本页直接采用人工校正工作簿的 23 / 21 / 22 页（发布门禁与准入、"
        "检查族状态、逐项检查）。自动检查器的旧状态已被人工裁决取代，不再重复展示。"
        "检查器的 HOLD / 受限只限制对应结论，不等于平台低分，也不把未知折成 0。",
    )]
    if manual.get("23"):
        blocks.append("<h3>发布门禁与准入（23 页）</h3>")
        blocks.append(_manual_sheet_table(manual["23"]))
    if manual.get("21"):
        blocks.append("<h3>Layer 3B 检查族（21 页）</h3>")
        blocks.append(_manual_sheet_table(manual["21"]))
    if manual.get("22"):
        count = max(0, len(manual["22"]) - 1)
        blocks.append(f"<details><summary>Layer 3B 逐项检查（22 页，{count} 项）</summary>")
        blocks.append(_manual_sheet_table(manual["22"]))
        blocks.append("</details>")
    if manual.get("23note"):
        blocks.append(
            '<p class="qual-note">以上 23 页各行共同的审计指针：'
            + _esc(" ".join(manual["23note"])) + "</p>"
        )
    blocks.append(
        '<p class="qual-note">表内文字为人工定稿原文；本页不另算分、不重新裁决。</p>'
    )
    return "".join(blocks)


def _layer3_view(results: EvalResults, order: Sequence[str]) -> str:
    """Layer 3 评测有效性（方案 §8 准入、§14 可信性、§14.3 发布门禁）。"""
    manual = (results.diagnostics or {}).get("人工定稿Layer3") or {}
    if manual.get("23"):
        return _manual_layer3_view(manual)
    status = results.layer_status or {}
    admission = dict(status.get("layer3a_detail") or {})
    validity = dict(status.get("layer3b_detail") or {})
    blocks: list[str] = [_section_head(
        "07 / Layer 3 evaluation validity",
        "评测有效性：评分前准入与评分后可信性",
        "Layer 3 不评价答案质量，只审这份评测本身可不可信。检查器的 FAIL 指评测资产或"
        "流程有问题，**不等于** Agent 得了低分；HOLD 是评分采信状态，**不等于**该指标"
        "得零分（§14.2、§16）。",
    )]
    blocks.append(_layer_status_block(status))
    if not admission and not validity:
        blocks.append(
            '<p class="qual-note">本批未产出 Layer 3 报告（<code>layer3a_report.json</code> / '
            "<code>layer3b_report.json</code> 缺失）。先执行 <code>admission</code> 与 "
            "<code>validity</code>。</p>"
        )
        return "".join(blocks)

    if admission:
        summary = admission.get("summary") or {}
        blocks.append(_section_head(
            "Layer 3A · pre-scoring admission",
            "评分前准入：三包能不能拿来评（Layer 3A）",
            "五道准入门 G-A1…G-A5 逐题逐维判定，输出 READY/HOLD/N/A/BLOCKED，"
            "**不按「核心字段非空」放行**（§8.2—§8.4）。未通过的条目排在最前，"
            "它挡的是维度，不是人。",
        ))
        chips = "".join([
            _chip(f"批次准入 {admission.get('batch_readiness') or '—'}"),
            _chip(f"允许正式评分 {admission.get('allows_formal_scoring')}"),
            _chip(f"检查 {summary.get('checks_total', len(admission.get('checks') or []))} 项"),
        ])
        blocks.append(f'<div class="chips">{chips}</div>')
        gate_rank = {"FAIL": 0, "UNKNOWN": 1, "HOLD": 2, "N/A": 3, "PASS": 4}
        checks = sorted(
            admission.get("checks") or [],
            key=lambda c: (gate_rank.get(str(c.get("check_status")), 5),
                           str(c.get("gate")), str(c.get("check_id"))),
        )
        cells = "".join(
            '<tr>'
            f'<td>{_esc(check.get("gate"))}</td>'
            f'<td>{_esc(check.get("check_id"))}</td>'
            f'<td class="left">{_esc(check.get("rule_name"))}</td>'
            f'<td>{_esc(_status_cn(check.get("check_status")))}</td>'
            f'<td class="left">{_esc(_truncate(check.get("observed_value"), 70))}</td>'
            f'<td class="left">{_esc(_truncate(check.get("remediation"), 50))}</td></tr>'
            for check in checks
        )
        blocks.append(
            '<div class="scroll"><table class="grid compact"><thead><tr>'
            "<th>准入门</th><th>检查ID</th><th>规则</th><th>检查状态</th><th>观测值</th>"
            "<th>修复动作</th>"
            f"</tr></thead><tbody>{cells}</tbody></table></div>"
        )
        matrix = admission.get("metric_readiness") or {}
        if matrix:
            tally: dict[str, int] = {}
            for per_metric in matrix.values():
                for state in (per_metric or {}).values():
                    tally[str(state)] = tally.get(str(state), 0) + 1
            blocks.append(
                '<p class="qual-note">逐维证据就绪：' + _esc(
                    "、".join(f"{_status_cn(key)} {value}"
                              for key, value in sorted(tally.items()))
                ) + "（逐条明细见 Excel「20_Layer3A逐维就绪」）。</p>"
            )

    if validity:
        summary = validity.get("summary") or {}
        families = validity.get("families") or {}
        if isinstance(families, list):
            families = {str(item.get("family_id") or index): item
                        for index, item in enumerate(families)}
        blocks.append(_section_head(
            "Layer 3B · post-scoring credibility",
            "评分后可信性：评分有没有按冻结合同做完（Layer 3B）",
            "八类检查逐项输出 VALID/HOLD/INVALID，并登记受影响维度、分数动作与修复动作"
            "（§14.1、§14.2）。局部异常只影响依赖该证据的维度。",
        ))
        chips = "".join([
            _chip(f"总体 {summary.get('overall') or '—'}"),
            _chip(f"检查 {summary.get('checks_total', 0)} 项"),
        ] + [
            _chip(f"{key} {value}")
            for key, value in sorted((summary.get("checks_by_status") or {}).items())
        ])
        blocks.append(f'<div class="chips">{chips}</div>')
        family_cells = "".join(
            f'<tr><th class="row">{_esc(family.get("family_id") or family_id)}</th>'
            f'<td class="left">{_esc(family.get("name_cn"))}</td>'
            f'<td>{_esc(_status_cn(family.get("status")))}</td>'
            f'<td>{"是" if family.get("critical_for_release") else "否"}</td>'
            f'<td class="left">{_esc(_truncate(family.get("detail"), 80))}</td></tr>'
            for family_id, family in sorted(families.items())
        )
        blocks.append(
            '<div class="scroll"><table class="grid compact"><thead><tr>'
            "<th>检查族</th><th>族名</th><th>族状态</th><th>关键族</th><th>说明</th>"
            f"</tr></thead><tbody>{family_cells}</tbody></table></div>"
        )
        family_rank = {"INVALID": 0, "HOLD": 1, "VALID": 2}
        checks = sorted(
            validity.get("checks") or [],
            key=lambda c: (family_rank.get(str(c.get("status")), 3),
                           str(c.get("family_id")), str(c.get("check_id"))),
        )
        check_cells = "".join(
            '<tr>'
            f'<td>{_esc(check.get("family_id"))}</td>'
            f'<td>{_esc(check.get("check_id"))}</td>'
            f'<td>{_esc(_status_cn(check.get("status")))}</td>'
            f'<td class="left">{_esc(_truncate(check.get("observed"), 70))}</td>'
            f'<td class="left">{_esc(_truncate(check.get("detail"), 70))}</td>'
            f'<td class="left">{_esc(_truncate(check.get("remediation"), 50))}</td></tr>'
            for check in checks
        )
        blocks.append(
            '<div class="scroll"><table class="grid compact"><thead><tr>'
            "<th>检查族</th><th>检查ID</th><th>状态</th><th>观测</th><th>说明</th>"
            "<th>修复动作</th>"
            f"</tr></thead><tbody>{check_cells}</tbody></table></div>"
        )
    return "".join(blocks)


def _evidence_family(evidence_type: str) -> str:
    """Collapse the judge's free-form ``source`` labels into a few families.

    The judge writes the part after ``/`` by hand, so the same kind of citation
    arrives as ``执行记录``, ``执行记录metrics``, ``执行记录.metrics`` and
    ``执行记录 tool_calls[0].args_excerpt`` -- four rows for one thing, in a
    breakdown whose only job is to show the proportions.  Keeping the leading
    run of non-ASCII characters merges those four while leaving genuinely
    different labels (``候选答案`` vs ``答案正文``) apart.  The Excel evidence
    sheet keeps the raw label, so nothing is lost from the register itself.
    """
    head, _, tail = evidence_type.partition("/")
    if not tail:
        return head
    kept = "".join(ch for ch in tail if ord(ch) > 127).strip()
    return f"{head}/{kept}" if kept else head


def _method_view(results: EvalResults) -> str:
    blocks: list[str] = [_section_head(
        "05 / Method & limits",
        "方法与限制",
        "本页给出复现所需的版本号、控制条件、证据登记口径与全部限制说明。"
        "限制不是免责声明：每一条都对应报告里一个具体读法的边界。",
    )]

    manual = manual_fix_summary(results)
    if manual:
        blocks.append(_manual_fix_method(manual))

    notes = list(results.notes)
    if note := gold_scope_note(results):
        notes.append(note)
    if notes:
        blocks.append(_section_head(
            "Limitations",
            "限制与说明",
            "这些说明同时出现在 09_版本与审计 工作表中，Excel 与 HTML 两版报告共用同一份文本。",
        ))
        blocks.append(
            '<article class="card pad">'
            "<ul class='notes'>"
            + "".join(f"<li>{_esc(_display_model_text(n))}</li>" for n in notes)
            + "</ul></article>"
        )

    # 用户口径（2026-10-27）：三个被测平台钉的是同一个模型
    # （DeepSeek-V4.1-Flash，含 huoshan / 日期后缀等写法），这是不变的设定，
    # 本页不再单列「各 agent 的模型」——那一栏只会把网关的写法差异误读成
    # 「控制条件不一致」。冻结资产声明的已知限制（LIM-001…）同样不再进 HTML：
    # 那批文字里的模型口径（DeepSeek-V4-Flash / GPT-5.6-Sol）是冻结资产的旧声明，
    # 与「三家统一 DeepSeek-V4.1-Flash」相冲突，摆在正文里只会误导读者。
    # 逐格观测值与审计口径仍在 09_版本与审计 工作表，Excel 侧保持原样。

    # --- 正确性拿什么当尺子 ------------------------------------------------
    # 只在「不是冻结 Gold」时单独成块：默认口径下正确性本来就不可评分，那种情况
    # 已由限制说明里那句缺口披露讲清楚，再摆一张表只是重复。
    gold = results.diagnostics.get("Gold对照") or {}
    if gold.get("动态Gold题数") or gold.get("独立重拓Gold题数"):
        rows: list[tuple[str, str]] = [
            ("口径", f"{gold.get('口径')}（生效：{gold.get('生效')}）"),
        ]
        if gold.get("动态Gold题数"):
            rows.append((
                f"{gold.get('动态Gold来源harness') or config.GOLD_HARNESS} 动态 Gold"
                f"（{gold['动态Gold题数']} 题）",
                f"来源模型 {_display_model_text(gold.get('动态Gold来源模型') or '未标注')} / 基准日 "
                f"{gold.get('动态Gold基准日') or '未标注'} / 目录 "
                f"{gold.get('来源目录') or '—'}；"
                + "、".join(gold.get("动态Gold") or []),
            ))
        if gold.get("独立重拓Gold题数"):
            rows.append((f"独立重拓 Gold（{gold['独立重拓Gold题数']} 题）",
                         "、".join(gold.get("独立重拓Gold") or [])))
        for task_id, why in sorted((gold.get("未生成的动态Gold") or {}).items()):
            rows.append((f"动态 Gold 缺口 · {task_id}", why))
        blocks.append(_section_head(
            "Gold basis",
            "正确性的判据来源",
            "正确性拿哪一份 Gold 判，决定了这个分该信到什么程度。独立取数的那一份不读"
            "任何 Agent 的回答；Gold 生成者的作答是**另一个 Agent 的独立作答**"
            "——与它一致不等于与事实一致。",
        ))
        blocks.append(
            '<article class="card pad"><div class="scroll"><table class="grid"><thead><tr>'
            "<th>来源</th><th class='left'>说明</th></tr></thead><tbody>"
            + "".join(
                f"<tr><th class='row'>{_esc(key)}</th>"
                f"<td class='left'>{_esc(value)}</td></tr>"
                for key, value in rows
            )
            + "</tbody></table></div></article>"
        )

    # --- evidence register ------------------------------------------------
    evidence = results.evidence
    if evidence:
        by_type: dict[str, int] = {}
        by_dimension: dict[str, int] = {}
        for item in evidence:
            family = _evidence_family(item.evidence_type)
            by_type[family] = by_type.get(family, 0) + 1
            by_dimension[item.dimension] = by_dimension.get(item.dimension, 0) + 1
        cited = sum(item.cited_count for item in evidence)
        blocks.append(_section_head(
            "Evidence register",
            "证据登记",
            "每条证据带稳定 ID，可回溯到具体 trace 文件、工作表与源记录位置；"
            "两个 Judge 引用同一段原文时合并为一条并累加被引用次数。"
            "下面的类型已归并同类标签，Excel「05_证据登记」保留逐条原始类型。",
        ))
        type_rows = "".join(
            f"<tr><th class='row'>{_esc(k)}</th><td>{v}</td></tr>"
            for k, v in sorted(by_type.items(), key=lambda kv: -kv[1])
        )
        dim_rows = "".join(
            f"<tr><th class='row'>{_esc(config.DIMENSION_CN.get(k, k))}</th><td>{v}</td></tr>"
            for k, v in sorted(by_dimension.items(), key=lambda kv: -kv[1])
        )
        blocks.append(
            '<div class="grid g2">'
            f'<article class="card pad"><div class="kicker">By type</div>'
            f"<h3>按证据类型（共 {len(evidence)} 条，累计被引用 {cited} 次）</h3>"
            f'<table class="grid compact"><tbody>{type_rows}</tbody></table></article>'
            f'<article class="card pad"><div class="kicker">By dimension</div>'
            "<h3>按对应维度</h3>"
            f'<table class="grid compact"><tbody>{dim_rows}</tbody></table></article>'
            "</div>"
        )

    # --- 评分到底读了什么 ---------------------------------------------------
    # 用户要求"三层评分各用了哪些输入"必须能一眼看全。这段是**静态清单**：它描述
    # 代码里的取数边界，不是本批数据。放在方法与限制页，避免读者把"评分输入"
    # 误解成"分数构成"。
    inputs = SCORING_INPUTS
    blocks.append(_section_head(
        "Scoring inputs",
        "评分输入与取数边界",
        "每一层只读它该读的东西。跨层读取会让「结果分」与「过程分」互相污染，"
        "也会让相对比较偷看绝对分——这两条是本评测最不能破的边界。",
    ))
    blocks.append(
        '<article class="card pad"><div class="scroll"><table class="grid">'
        "<thead><tr><th>层级</th><th class='left'>参与评分的内容</th>"
        "<th class='left'>边界（明确不读／不改）</th></tr></thead><tbody>"
        + "".join(
            f"<tr><th class='row'>{_esc(name)}</th>"
            f"<td class='left'>{_esc(reads)}</td>"
            f"<td class='left'>{_esc(avoids)}</td></tr>"
            for name, reads, avoids in inputs
        )
        + "</tbody></table></div></article>"
    )

    # --- 运行分母 -----------------------------------------------------------
    denominator = results.diagnostics.get("运行分母") or {}
    if denominator:
        identity = denominator.get("分母一致")
        blocks.append(_section_head(
            "Run denominators",
            "运行分母与排除清单",
            "方案 §16 要求任务数、有效数、受限数和失败数同分母；§8.4 要求被排除的运行"
            "单列。受限不是失败：它的分能看，只是不能当作完整无保留的正式分参与排名。",
        ))
        blocks.append(
            '<article class="card pad"><div class="kicker">Denominator</div>'
            f"<h3>计划 {_esc(denominator.get('计划任务数'))} = "
            f"有效 {_esc(denominator.get('有效数'))} + "
            f"受限 {_esc(denominator.get('受限数'))} + "
            f"失败 {_esc(denominator.get('失败数'))}"
            f" <span class='sub'>（实际运行 {_esc(denominator.get('实际运行数'))}；"
            f"恒等 {'成立' if identity else '不成立'}）</span></h3>"
        )
        excluded = denominator.get("单列清单") or []
        if excluded:
            blocks.append(
                '<div class="scroll"><table class="grid compact"><thead><tr>'
                "<th>运行</th><th>分类</th><th class='left'>原因</th></tr></thead><tbody>"
                + "".join(
                    f"<tr><th class='row'>{_esc(item.get('run_id'))}</th>"
                    f"<td>{_esc(item.get('分类'))}</td>"
                    f"<td class='left'>{_esc(item.get('原因'))}</td></tr>"
                    for item in excluded
                )
                + "</tbody></table></div>"
            )
        else:
            blocks.append("<p class='sub'>本轮没有受限或失败的运行需要单列。</p>")
        blocks.append("</article>")

    # --- 口径说明（有意偏离） ----------------------------------------------
    blocks.append(_section_head(
        "Documented deviations",
        "与方案正文的三处有意偏离",
        "这三处不是遗漏，而是实现时必须做的取舍；每一条都写清了补偿措施，"
        "读者可以据此判断分数该信到什么程度。",
    ))
    blocks.append(
        '<article class="card pad"><ul class="notes">'
        "<li><b>覆盖不足时按可用权重归一。</b>方案 §9.6 要求「应评分但 UNKNOWN 不得"
        "临时删权后仍称完整分」。实现上仍计算一个可用权重内的分供定位与并列展示，"
        "但同时披露 available_weight / total_weight，并由 Layer 3B 的 B-MS-002/003"
        "与发布门禁的「必评维度无 UNKNOWN」阻断正式发布——分数可用，正式结论不可用。</li>"
        "<li><b>HardGate 封顶不自动执行。</b>official_score = 扣分后的原始分；"
        "capped_score 只作影响预览。方案 §13 要求人工裁决后按冻结政策处置，"
        "而本批没有已批准的封顶政策（HARDGATE_CAPS_APPROVED=False）。</li>"
        "<li><b>同根因候选合并后只封顶一次。</b>候选按 label 合并，封顶按最严重一级"
        "执行一次，不在各维度重复扣固定分；B-HG-005 直接复算 capped_score 校验。</li>"
        "</ul></article>"
    )

    # --- §17 交付物索引 -----------------------------------------------------
    deliverables = DELIV.index_rows(results)
    if deliverables:
        blocks.append(_section_head(
            "Deliverables",
            "§17 产出文件索引",
            "方案 §17 用文档名描述交付物，落盘用的是工程名。这张表把两者对上，"
            "「未生成」即点名缺失项；Excel 的 25_产出文件索引 与本表同源。",
        ))
        blocks.append(
            '<article class="card pad"><div class="scroll"><table class="grid compact">'
            "<thead><tr><th>§17 文件</th><th class='left'>实际产物</th>"
            "<th>必需性</th><th>状态</th></tr></thead><tbody>"
            + "".join(
                f"<tr><th class='row'>{_esc(row.get('§17 文件'))}</th>"
                f"<td class='left'><code>{_esc(str(row.get('实际产物')).replace(chr(10), '<br>'))}</code></td>"
                f"<td>{_esc(row.get('必需性'))}</td>"
                f"<td>{_esc(row.get('状态'))}</td></tr>"
                for row in deliverables
            )
            + "</tbody></table></div></article>"
        )

    # --- versions ---------------------------------------------------------
    diag = results.diagnostics
    rows = "".join(
        f"<tr><th class='row'>{_esc(k)}</th><td class='left'>{_esc(v)}</td></tr>"
        for k, v in diag.items() if not isinstance(v, (dict, list))
    )
    rows += "".join(
        f"<tr><th class='row'>{_esc(k)}</th><td class='left'>{_esc(v)}</td></tr>"
        for k, v in (diag.get("versions") or {}).items()
    )
    rows += "".join(
        f"<tr><th class='row'>{_esc(b.get('judge_id'))} 模型</th>"
        f"<td class='left'>{_esc(b.get('resolved'))}（{_esc(b.get('resolution'))}）</td></tr>"
        for b in results.judge_bindings
    )
    rows += "".join(
        f"<tr><th class='row'>{_esc(h)} 跑批脚本</th><td class='left'>{_esc(p)}</td></tr>"
        for h, p in sorted((diag.get("跑批脚本") or {}).items())
    )
    blocks.append(_section_head(
        "Reproducibility",
        "版本与诊断",
        "复现本报告所需的最小信息：批次、协议、提示词、评分资产与 Judge 绑定。",
    ))
    blocks.append(
        '<div class="scroll"><table class="grid">'
        f"<tbody>{rows}</tbody></table></div>"
    )
    return "".join(blocks)


# --------------------------------------------------------------------------
# Data island for the client-side dialog
# --------------------------------------------------------------------------

def _agents_payload(agents: dict[str, Any]) -> dict[str, Any]:
    """``agents`` 块进 HTML 的副本：子会话的逐次调用只带摘录。

    全文在报告的 ``12_子Agent工具调用明细`` 表里（Excel 单元格放得下 32000 字），
    HTML 是给人快速扫的——把 106 次调用的完整入参与返回体嵌进单文件报告会让它
    涨到几 MB 且没法读。所以这里截，并在字段名上如实标 ``_excerpt``。
    """
    items = agents.get("items")
    if not items:
        return agents
    out = dict(agents)
    out["items"] = []
    for item in items:
        copy = dict(item)
        copy["tool_calls"] = [
            {
                "seq": call.get("seq"),
                "name": call.get("name") or "",
                "status": call.get("status") or "",
                "args_excerpt": _truncate(call.get("args"), 400),
                "result_excerpt": _truncate(call.get("result"), 600),
                "error_excerpt": _truncate(call.get("error"), 200),
            }
            for call in (item.get("tool_calls") or [])
        ]
        out["items"].append(copy)
    return out


def _task_payload(results: EvalResults, order: Sequence[str]) -> list[dict[str, Any]]:
    """Per-task detail the dialog renders, trimmed to what it actually shows."""
    evidence = results.evidence_by_run()
    out: list[dict[str, Any]] = []
    for task_id in sorted({r.task_id for r in results.records}):
        question = results.questions.get(task_id)
        records = [r for r in results.records if r.task_id == task_id]
        platforms = []
        for harness in order:
            record = next((r for r in records if r.harness == harness), None)
            if record is None:
                continue
            score = record.score_for("P1")
            dimensions = []
            for dimension in (score.dimensions if score else []):
                dimensions.append({
                    "name": dimension.dimension,
                    "cn": dimension.dimension_cn,
                    "weight": dimension.weight,
                    "ownership": dimension.ownership,
                    "judge": dimension.judge_consensus,
                    "validator": dimension.validator_score,
                    "cap": dimension.validator_cap,
                    "final": dimension.final_score,
                    "source": dimension.final_source,
                    "status": STATUS_CN.get(dimension.score_status, dimension.score_status),
                    "evidence": _truncate(dimension.validator_evidence, 220),
                    "note": dimension.note,
                })
            quotes = [
                {"dimension": item.dimension, "quote": _truncate(item.quote, 260),
                 "locator": f"{item.source_file} · {item.source_sheet} · {item.source_locator}",
                 "type": item.evidence_type, "cited": item.cited_count}
                for item in (evidence.get(record.run_id) or [])[:6]
            ]
            # 过程轨迹：计划进评测包，思考全文不进——但两者都在这里给人看。
            runlog = record.runlog or {}
            plan = runlog.get("plan") or {}
            reasoning = runlog.get("reasoning") or {}
            platforms.append({
                "harness": harness,
                "score_p1": score.official_score if score else None,
                "score_p2": (record.score_for("P2").official_score
                             if record.score_for("P2") else None),
                # 正式分 = 原始加权分 − 过程扣分。三个数一起给，读者才看得出分是
                # 怎么来的；只给最终分的话，扣分就成了一条不可见的暗扣。
                "raw_score": score.raw_score if score else None,
                "penalty": {
                    "points": (score.process_penalty if score else 0) or 0,
                    "reason": _truncate(score.penalty_reason if score else "", 300),
                    "first_failure": bool((score.failure_profile or {}).get("first_failure")),
                    "attempts": (score.failure_profile or {}).get("attempts_to_success"),
                    "recovered": (score.failure_profile or {}).get("recovered"),
                    "unrecovered": (score.failure_profile or {}).get("unrecovered_tools") or [],
                    "detail": _truncate((score.failure_profile or {}).get("detail"), 260),
                    "visible": (score.failure_profile or {}).get("observable"),
                },
                "scorecard": score.scorecard_id if score else "",
                "available_weight": score.available_weight if score else None,
                "status": run_status_cn(score),
                "not_scorable_reason": score.not_scorable_reason if score else "",
                "hardgate_level": score.hardgate_level if score else "无",
                "hardgates": [
                    {"label": g.label, "level": g.level, "agreement": g.agreement,
                     "reason": _truncate(g.reason, 200), "decision": g.human_decision,
                     "decision_label": g.human_decision_label,
                     "reviewer": g.human_reviewer,
                     "effect": _truncate(g.human_effect, 200),
                     "review_note": _truncate(g.human_note, 300),
                     "proposed_by": "、".join(g.proposed_by or []) or g.agreement,
                     "j1_reason": _truncate(_hardgate_side_reason(g, "J1"), 260),
                     "j2_reason": _truncate(_hardgate_side_reason(g, "J2"), 260),
                     "j1_proposed": "J1" in (g.proposed_by or []),
                     "j2_proposed": "J2" in (g.proposed_by or [])}
                    for g in ((score.hardgate if score else None) or record.hardgates or [])
                ],
                "dimensions": dimensions,
                "quotes": quotes,
                "plan": {
                    "has_plan": bool(plan.get("has_plan")),
                    "source": plan.get("source") or "none",
                    "item_count": plan.get("item_count") or 0,
                    "snapshots": plan.get("snapshots") or 0,
                    "items": [
                        {"content": _truncate(item.get("content"), 200),
                         "status": item.get("status") or ""}
                        for item in (plan.get("items") or [])[:12]
                    ],
                },
                "reasoning": {
                    "block_count": reasoning.get("block_count") or 0,
                    "chars": reasoning.get("chars") or 0,
                    "excerpt": _truncate(
                        "\n\n".join(b.get("text") or ""
                                    for b in (reasoning.get("blocks") or [])[:2]), 600),
                },
                "approvals": [
                    {"tool": a.get("tool") or "", "reason": _truncate(a.get("reason"), 200)}
                    for a in (runlog.get("approvals") or [])[:4]
                ],
                "agents": _agents_payload(runlog.get("agents") or {}),
            })
        out.append({
            "task_id": task_id,
            "mode": task_mode(results, task_id),
            "type": question.task_type if question else "",
            "scorecard": question.scorecard_id if question else "",
            "difficulty": question.difficulty if question else "",
            "artifact_required": bool(question and question.artifact_required),
            "gold_status": question.gold_status if question else "",
            "query": question.query if question else "",
            "flags": task_flags(results, task_id),
            "platforms": platforms,
        })
    return out


# --------------------------------------------------------------------------
# Stylesheet
# --------------------------------------------------------------------------

CSS = """
:root{
  color-scheme:light;
  --bg:#f4f6fa; --card:#ffffff; --panel:#f7f9fc; --ink:#1f2933; --muted:#5c6b7a;
  --border:#d3dae4; --grid:#e4e9f0; --shadow:0 1px 2px rgba(20,32,50,.06),0 8px 24px -16px rgba(20,32,50,.28);
  --codex:#b4552a; --claude:#8c3a52; --dsh:#3f7d5c; --openclaw:#6b4c9a;
  --workbuddy:#8a6d1f;
  --teal:#2f7d52; --blue:#2f6f9f; --amber:#b8860b; --red:#b23a48; --violet:#6b4c9a;
  --radius:10px;
}
:root[data-theme="dark"]{
  color-scheme:dark;
  --bg:#12161c; --card:#1a2028; --panel:#161c24; --ink:#e6ebf2; --muted:#9aa7b6;
  --border:#2c3540; --grid:#252d38; --shadow:0 1px 2px rgba(0,0,0,.4),0 8px 24px -16px rgba(0,0,0,.8);
  --codex:#e0875a; --claude:#d4869c; --dsh:#63b189; --openclaw:#a98cd8;
  --workbuddy:#d7b45a;
  --teal:#63b189; --blue:#5b9fd4; --amber:#d7a83e; --red:#e0707f; --violet:#a98cd8;
}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--ink);
  font-family:"Segoe UI","Microsoft YaHei",system-ui,-apple-system,sans-serif;
  font-size:14px;line-height:1.6;-webkit-font-smoothing:antialiased}
a{color:var(--blue)}
.shell{max-width:1200px;margin:0 auto;padding:0 24px}
.progress{position:fixed;top:0;left:0;height:3px;width:0;z-index:60;
  background:linear-gradient(90deg,var(--blue),var(--teal));transition:width .1s linear}
/* ---- topbar ---- */
.topbar{position:sticky;top:0;z-index:50;background:var(--bg);
  border-bottom:1px solid var(--border)}
@supports (background:color-mix(in srgb,red 50%,transparent)){
  .topbar{background:color-mix(in srgb,var(--bg) 88%,transparent);backdrop-filter:blur(10px)}
}
.top-inner{display:flex;align-items:center;gap:18px;min-height:58px;flex-wrap:wrap}
.brand{display:flex;align-items:center;gap:10px;font-weight:700;letter-spacing:.02em}
.brand .mark{display:grid;place-items:center;width:28px;height:28px;border-radius:8px;
  background:var(--ink);color:var(--bg);font-size:14px}
.brand small{display:block;font-weight:500;color:var(--muted);font-size:11px;letter-spacing:.06em}
.tabs{display:flex;gap:4px;flex:1;flex-wrap:wrap}
.tabs button{appearance:none;border:1px solid transparent;background:transparent;color:var(--muted);
  font:inherit;font-size:13px;padding:6px 12px;border-radius:999px;cursor:pointer}
.tabs button:hover{color:var(--ink);background:var(--panel)}
.tabs button[aria-selected="true"]{background:var(--ink);color:var(--bg);font-weight:600}
.tools{display:flex;gap:8px}
.tools button{appearance:none;border:1px solid var(--border);background:var(--card);color:var(--ink);
  font:inherit;font-size:12px;padding:5px 11px;border-radius:8px;cursor:pointer}
.tools button:hover{border-color:var(--muted)}
/* ---- hero ---- */
.hero{padding:36px 0 8px}
.eyebrow{font-size:12px;letter-spacing:.14em;text-transform:uppercase;color:var(--muted);font-weight:600}
.hero h1{font-size:32px;line-height:1.25;margin:10px 0 12px;letter-spacing:-.01em}
.hero h1 span{display:block;font-size:16px;font-weight:500;color:var(--muted);margin-top:8px;letter-spacing:0}
.lead{max-width:820px;color:var(--muted);font-size:15px;margin:0 0 18px}
.chips{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:18px}
.chip{display:inline-flex;gap:6px;align-items:center;font-size:12px;padding:4px 11px;border-radius:999px;
  background:var(--card);border:1px solid var(--border);color:var(--muted)}
.chip b{color:var(--ink);font-weight:600}
.hero-note{display:grid;grid-template-columns:auto 1fr;gap:20px;align-items:center;
  background:var(--card);border:1px solid var(--border);border-radius:var(--radius);
  padding:18px 20px;box-shadow:var(--shadow)}
.hero-lenses{display:flex;flex-direction:column;gap:10px;min-width:260px}
.hero-lens-row{display:flex;justify-content:space-between;gap:14px;align-items:baseline;
  border-left:3px solid var(--c,var(--border));padding-left:12px}
.hero-lens-row small{color:var(--muted);font-size:12px}
.hero-lens-row b{font-size:18px}
.hero-note p{margin:0;color:var(--muted);font-size:13px}
/* ---- sections ---- */
main{padding-bottom:60px}
.view{animation:fade .18s ease-out}
@keyframes fade{from{opacity:0;transform:translateY(4px)}to{opacity:1;transform:none}}
.js .view{display:none}
.js .view.active{display:block}
.section-head{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,420px);gap:24px;
  align-items:end;margin:40px 0 16px;padding-bottom:10px;border-bottom:2px solid var(--border)}
.section-head .kicker{font-size:11px;letter-spacing:.14em;text-transform:uppercase;
  color:var(--muted);font-weight:700}
.section-head h2{font-size:22px;margin:6px 0 0}
.section-head p{margin:0;color:var(--muted);font-size:13px}
h3{font-size:15px;margin:0 0 10px}
h4{font-size:14px;margin:0 0 6px}
.kicker{font-size:11px;letter-spacing:.12em;text-transform:uppercase;color:var(--muted);
  font-weight:700;margin-bottom:4px}
/* ---- cards ---- */
.card{background:var(--card);border:1px solid var(--border);border-radius:var(--radius);
  padding:16px 18px;box-shadow:var(--shadow)}
.card.pad{padding:18px 20px}
/* 布局栅格：**必须限定 div**。``.grid`` 同时是表格类（``<table class="grid">``），
   而 ``display:grid`` 会把 ``<thead>`` 降级成 ``display:block``，破坏表格内部布局：
   表头行的盒被位移，首行单元格的上边框被盖住——报告里看到的就是表头与表体之间
   那道「断层」。只用 ``.grid`` 做选择器时两条用法会互相污染。 */
div.grid{display:grid;gap:16px}
.g2{grid-template-columns:repeat(auto-fit,minmax(330px,1fr))}
.verdict-hero{display:grid;grid-template-columns:minmax(0,1.6fr) minmax(0,1fr);gap:24px;
  border-left:4px solid var(--blue);padding:22px 24px}
.verdict-status{font-size:22px;margin:0 0 8px;line-height:1.35}
.verdict-next{margin:0 0 6px;color:var(--muted);font-size:13px}
.verdict-next.muted{font-style:italic}
.verdict-side{display:flex;flex-direction:column;gap:10px}
.verdict-fact{border-left:3px solid var(--c,var(--border));padding:8px 0 8px 12px}
.verdict-fact small{display:block;color:var(--muted);font-size:11px}
.verdict-fact b{font-size:17px}
.kpi-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:14px;margin-top:16px}
.kpi{display:flex;flex-direction:column;gap:2px;border-top:3px solid var(--accent,var(--border))}
.kpi strong{font-size:24px;letter-spacing:-.01em}
.kpi span{font-size:13px;font-weight:600}
.kpi small{color:var(--muted);font-size:11px;line-height:1.45}
.final-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:14px;margin-top:16px}
.final-layer{position:relative;padding-top:20px}
.layer-no{position:absolute;top:12px;right:16px;font-size:26px;font-weight:800;
  color:var(--border);letter-spacing:-.02em}
.final-layer p{margin:0;color:var(--muted);font-size:13px}
.rank-list{list-style:none;margin:0;padding:0}
.rank-list li{display:grid;grid-template-columns:26px 1fr auto;gap:10px;align-items:baseline;
  padding:9px 0;border-bottom:1px solid var(--grid)}
.rank-list li:last-child{border-bottom:0}
.rank-no{font-size:12px;color:var(--muted);font-weight:700}
.rank-name{font-weight:700;border-left:3px solid var(--c,var(--border));padding-left:8px}
.rank-list b{font-variant-numeric:tabular-nums}
.rank-list small{grid-column:2/4;color:var(--muted);font-size:11px}
.qual-note{color:var(--muted);font-size:12px;margin:12px 0 0}
.decision-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:16px}
.decision{border-top:3px solid var(--teal)}
.decision.cannot{border-top-color:var(--red)}
.decision ul{margin:0;padding-left:18px;color:var(--muted);font-size:13px}
.decision li{margin-bottom:7px}
.gate-strip{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-top:14px}
.gate-cell{border:1px solid var(--border);border-left:3px solid var(--c,var(--border));
  border-radius:8px;padding:10px;text-align:center}
.gate-cell b{display:block;font-size:20px}
.gate-cell small{color:var(--muted);font-size:11px}
.profiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px}
.cta-row{display:flex;gap:10px;flex-wrap:wrap;margin-top:20px}
.cta{appearance:none;font:inherit;font-size:13px;padding:8px 16px;border-radius:8px;
  border:1px solid var(--border);background:var(--card);color:var(--ink);cursor:pointer}
.cta:hover{border-color:var(--muted)}
.cta.primary{background:var(--ink);color:var(--bg);border-color:var(--ink);font-weight:600}
.profile{border-top:3px solid var(--c,var(--border))}
.profile-head{display:flex;justify-content:space-between;align-items:flex-start;gap:14px}
.profile-head h3{margin:0;font-size:19px}
.pair{text-align:right;font-variant-numeric:tabular-nums}
.pair b{font-size:20px}
.pair span{display:block;color:var(--muted);font-size:14px}
.profile-role{margin:12px 0 10px;color:var(--muted);font-size:12px}
.traits{display:flex;flex-wrap:wrap;gap:6px}
.trait{font-size:11px;padding:3px 9px;border-radius:999px;background:var(--panel);
  border:1px solid var(--border);color:var(--muted)}
.trait.risk{border-color:var(--red);color:var(--red)}
/* ---- tables ---- */
table{border-collapse:collapse;width:100%;font-size:13px}
.grid th,.grid td,.heat th,.heat td{border:1px solid var(--border);padding:6px 9px;text-align:right}
.grid th,.heat th{background:var(--panel);color:var(--muted);font-weight:600}
/* ``th.row`` 是每张表最左的标签列：左对齐、不换行。``nowrap`` 是给
   ``white-space`` 用的，但它不阻止浏览器**压缩列宽**——实测 1400px 视口下
   表格的自动列宽算法把这列算得比内容窄，中文标签就一字一行竖排下来
   （「平均总Token（父+子）」断成十几行）。所以把这一列的宽度也锁住：
   不设宽度时它会跟着数字列一起被挤压。``width:1%`` + ``nowrap`` 是标准的
   「按内容宽度、且不参与分配剩余空间」写法。 */
.grid th.row,.heat th.row{text-align:left;white-space:nowrap;width:1%;color:var(--ink);font-weight:600}
.grid td.left,.grid th.left,.heat td.left,.heat th.left{text-align:left}
.grid.compact{font-size:12px}
.grid.compact th,.grid.compact td{padding:4px 8px}
/* 子 Agent 的逐次调用表：嵌在外层表的单元格里，参数与返回是长文本，
   左对齐 + 折行才读得了（.grid 默认右对齐是给数字用的）。 */
.grid.inner{font-size:12px;margin:6px 0}
.grid.inner th,.grid.inner td{text-align:left;vertical-align:top;padding:4px 8px}
.grid.inner code{white-space:pre-wrap;word-break:break-all;font-size:11px}
tr.sub-tools td{text-align:left;padding:2px 8px}
tr.sub-tools summary{cursor:pointer;color:var(--muted);font-size:12px}
.heat{font-size:11px}
/* 题号 ``qNN``：与跑批 trace 的「序号」列、run_id 尾段是同一个数。行首摆一个，
   报告上的某格可疑时就能直接按序号回查轨迹，不必再靠题面认题。 */
.seq{margin-left:6px;padding:0 4px;border-radius:3px;background:var(--panel);
     color:var(--muted);font-size:10px;font-weight:600;vertical-align:middle}
.heat td{text-align:center;min-width:54px;font-variant-numeric:tabular-nums}
/* 表头跟随同列内容的对齐：``.grid th`` 默认右对齐，标签/文本列由 ``.left`` 拉回
   （``.grid td.left,.grid th.left`` 已有），热力表整列居中。类名不是手写的，由
   ``report_three_views.align_table_headers`` 在成稿后按「表体首行同类名」补齐。 */
.grid th.center,.heat th.center{text-align:center}
.scroll{overflow-x:auto}
.muted{color:var(--muted)}
/* 公式代入列：等宽字体让 0.40×1.0000 ÷ 0.70 这类式子能对齐读 */
.mono{font-family:ui-monospace,SFMono-Regular,Consolas,"Liberation Mono",monospace;font-size:12px;white-space:pre-wrap}
.util{display:grid;grid-template-columns:1fr auto;gap:4px 8px;align-items:center;min-width:170px}
.util-track{position:relative;height:8px;border-radius:4px;background:var(--panel);
  border:1px solid var(--border);overflow:hidden}
.util-track i{display:block;height:100%;width:var(--w);background:var(--c,var(--blue))}
.util-mark{position:absolute;left:62.5%;top:-2px;bottom:-2px;width:1px;background:var(--muted);opacity:.6}
.util b{font-size:12px}
.util small{grid-column:1/3;color:var(--muted);font-size:10px}
/* ---- charts ---- */
.chart{width:100%;height:auto;display:block}
.legend{display:flex;gap:16px;flex-wrap:wrap;margin:10px 0 0;font-size:12px;color:var(--muted)}
.legend span{display:flex;align-items:center;gap:6px}
.swatch{width:12px;height:12px;border-radius:2px;display:inline-block}
.empty{color:var(--muted);font-style:italic}
/* ---- task workbench ---- */
.filters{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:16px}
.filter,.search{appearance:none;font:inherit;font-size:12px;padding:6px 12px;border-radius:999px;
  border:1px solid var(--border);background:var(--card);color:var(--muted);cursor:pointer}
.filter.active{background:var(--ink);color:var(--bg);border-color:var(--ink);font-weight:600}
.search{cursor:text;min-width:220px;color:var(--ink)}
.count{font-size:12px;color:var(--muted);margin-left:auto}
.task-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:14px}
.task-card{cursor:pointer;transition:transform .12s ease,border-color .12s ease}
.task-card:hover,.task-card:focus{transform:translateY(-2px);border-color:var(--muted);outline:none}
.task-card header{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:8px}
.task-card header b{font-size:15px}
.tag{font-size:10px;padding:2px 7px;border-radius:4px;background:var(--panel);
  border:1px solid var(--border);color:var(--muted)}
.task-card .q{margin:0 0 12px;color:var(--muted);font-size:12px;min-height:34px}
.mini-scores{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}
.mini{border-left:3px solid var(--c,var(--border));padding-left:8px}
.mini small{display:block;color:var(--muted);font-size:10px}
.mini b{font-size:17px;font-variant-numeric:tabular-nums}
.mini span{display:block;color:var(--muted);font-size:11px;font-variant-numeric:tabular-nums}
.task-card .badges{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-top:12px}
.badge{font-size:10px;padding:2px 8px;border-radius:999px;border:1px solid var(--border)}
.badge.risk{border-color:var(--red);color:var(--red)}
.badge.warn{border-color:var(--amber);color:var(--amber)}
.badge.muted{color:var(--muted)}
.task-card .hint{font-size:10px;color:var(--muted);margin-left:auto}
/* ---- dialog ---- */
dialog{border:1px solid var(--border);border-radius:14px;background:var(--card);color:var(--ink);
  max-width:940px;width:calc(100% - 40px);max-height:88vh;padding:0;box-shadow:0 24px 60px -20px rgba(0,0,0,.5)}
dialog::backdrop{background:rgba(12,18,26,.55);backdrop-filter:blur(2px)}
.dialog-head{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;
  padding:18px 22px;border-bottom:1px solid var(--border);position:sticky;top:0;background:var(--card);
  border-radius:14px 14px 0 0}
.dialog-head h2{margin:0;font-size:19px}
.dialog-actions{display:flex;gap:8px;align-items:center}
.dialog-nav,.dialog-actions .close{appearance:none;font:inherit;font-size:12px;padding:5px 11px;
  border-radius:8px;border:1px solid var(--border);background:var(--panel);color:var(--ink);cursor:pointer}
.dialog-actions .close{font-size:16px;line-height:1;padding:5px 10px}
.dialog-body{padding:18px 22px 26px;overflow-y:auto;max-height:calc(88vh - 76px)}
.dialog-scores{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin-bottom:18px}
.dscore{border:1px solid var(--border);border-left:3px solid var(--c,var(--border));border-radius:8px;padding:10px 12px}
.dscore small{display:block;color:var(--muted);font-size:11px}
.dscore b{font-size:20px;font-variant-numeric:tabular-nums}
.dscore span{color:var(--muted);font-size:11px}
.dialog-body h4{margin:20px 0 8px;font-size:14px;color:var(--muted);letter-spacing:.04em;
  text-transform:uppercase}
.dialog-body p{margin:0 0 8px;font-size:13px}
.quote{border-left:3px solid var(--border);padding:6px 0 6px 12px;margin-bottom:8px}
.quote small{display:block;color:var(--muted);font-size:11px;margin-top:3px}
/* ---- 过程轨迹（思考 / 计划 / 审批） ---- */
details.process{border:1px solid var(--border);border-radius:8px;padding:8px 12px;margin-bottom:10px}
details.process>summary{cursor:pointer;font-size:13px;color:var(--muted);letter-spacing:.03em}
ol.plan{margin:6px 0 8px;padding-left:22px;font-size:13px}
ol.plan li{margin-bottom:4px}
ol.plan small{color:var(--muted);margin-left:6px;font-size:11px}
pre.trace{background:var(--panel);border:1px solid var(--border);border-radius:6px;
  padding:10px;font-size:12px;line-height:1.55;white-space:pre-wrap;word-break:break-word;
  max-height:280px;overflow-y:auto;margin:6px 0 10px}
/* ---- footer ---- */
footer.page{margin-top:40px;padding:22px 0 40px;border-top:1px solid var(--border);
  color:var(--muted);font-size:12px;display:flex;justify-content:space-between;gap:16px;flex-wrap:wrap}
ul.notes{padding-left:20px;margin:0;color:var(--muted);font-size:13px}
ul.notes li{margin-bottom:7px}
td.warn,.warn{color:var(--red)}
/* ---- responsive / print ---- */
@media (max-width:860px){
  .section-head{grid-template-columns:1fr;gap:6px}
  .verdict-hero{grid-template-columns:1fr}
  .hero h1{font-size:25px}
  .gate-strip{grid-template-columns:repeat(2,1fr)}
}
@media print{
  :root{--bg:#fff;--card:#fff;--shadow:none}
  .topbar,.progress,.tools,.tabs,.filters,.back-top,.task-card .hint{display:none!important}
  .view{display:block!important;break-inside:avoid}
  .card{break-inside:avoid;box-shadow:none}
  body{font-size:11px}
  .hero{padding-top:0}
}
"""


def _legend(order: Sequence[str]) -> str:
    items = "".join(
        f'<span><i class="swatch" style="background:{harness_colour(h, order)}"></i>{_esc(h)}</span>'
        for h in order
    )
    return f'<div class="legend">{items}</div>'


# --------------------------------------------------------------------------
# Client-side behaviour
# --------------------------------------------------------------------------

SCRIPT = """
(function(){
  var root = document.documentElement;
  var dataEl = document.getElementById('report-data');
  var data = {tasks: []};
  try { data = JSON.parse(dataEl.textContent || '{}'); } catch (e) {}
  var tasks = data.tasks || [];
  var byId = {};
  tasks.forEach(function(t){ byId[t.task_id] = t; });

  // --- tabs ---
  var tabs = Array.prototype.slice.call(document.querySelectorAll('.tabs button'));
  function show(view){
    tabs.forEach(function(b){ b.setAttribute('aria-selected', String(b.dataset.view === view)); });
    document.querySelectorAll('.view').forEach(function(s){
      s.classList.toggle('active', s.id === view);
    });
    if (location.hash.slice(1) !== view) history.replaceState(null, '', '#' + view);
  }
  tabs.forEach(function(b){ b.addEventListener('click', function(){ show(b.dataset.view); window.scrollTo({top:0,behavior:'smooth'}); }); });
  document.querySelectorAll('[data-goto]').forEach(function(b){
    b.addEventListener('click', function(){ show(b.dataset.goto); });
  });
  var initial = location.hash.slice(1);
  show(tabs.some(function(b){ return b.dataset.view === initial; }) ? initial : 'threeviews');

  // --- progress bar ---
  var bar = document.getElementById('progress');
  function onScroll(){
    var h = document.documentElement.scrollHeight - window.innerHeight;
    bar.style.width = (h > 0 ? (window.scrollY / h) * 100 : 0) + '%';
  }
  window.addEventListener('scroll', onScroll, {passive:true});
  onScroll();

  // --- theme ---
  var themeBtn = document.getElementById('themeBtn');
  var saved = null;
  try { saved = localStorage.getItem('harness-report-theme'); } catch (e) {}
  if (saved) root.setAttribute('data-theme', saved);
  themeBtn.addEventListener('click', function(){
    var next = root.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
    root.setAttribute('data-theme', next);
    try { localStorage.setItem('harness-report-theme', next); } catch (e) {}
  });
  document.getElementById('printBtn').addEventListener('click', function(){ window.print(); });

  // --- task filters ---
  var grid = document.getElementById('taskGrid');
  var cards = Array.prototype.slice.call(grid.querySelectorAll('.task-card'));
  var search = document.getElementById('taskSearch');
  var activeFilter = 'all';
  function apply(){
    var q = (search.value || '').trim().toLowerCase();
    var shown = 0;
    cards.forEach(function(card){
      var task = byId[card.dataset.task] || {};
      var flags = (card.dataset.flags || '').split(' ');
      var mode = card.dataset.mode || '';
      var okFilter = activeFilter === 'all'
        || (activeFilter.indexOf('mode:') === 0 ? mode === activeFilter.slice(5)
            : flags.indexOf(activeFilter) >= 0);
      var hay = (card.dataset.task + ' ' + (card.dataset.seq || '') + ' ' + (task.query || '') + ' ' + (task.type || '')).toLowerCase();
      var okSearch = !q || hay.indexOf(q) >= 0;
      var ok = okFilter && okSearch;
      card.style.display = ok ? '' : 'none';
      if (ok) shown++;
    });
    document.getElementById('taskCount').textContent = shown + ' / ' + cards.length;
  }
  document.querySelectorAll('.filters .filter').forEach(function(btn){
    btn.addEventListener('click', function(){
      document.querySelectorAll('.filters .filter').forEach(function(b){ b.classList.remove('active'); });
      btn.classList.add('active');
      activeFilter = btn.dataset.filter;
      apply();
    });
  });
  search.addEventListener('input', apply);

  // --- task dialog ---
  var dialog = document.getElementById('taskDialog');
  var order = [];
  var current = null;
  function fmt(v, d){ return (v === null || v === undefined) ? '—' : Number(v).toFixed(d === undefined ? 2 : d); }
  function esc(s){ var d = document.createElement('div'); d.textContent = s == null ? '' : String(s); return d.innerHTML; }

  function render(task){
    document.getElementById('dialogKicker').textContent =
      [task.mode, task.type, task.scorecard, task.difficulty ? '难度 ' + task.difficulty : '']
        .filter(Boolean).join(' · ');
    document.getElementById('dialogTitle').textContent = task.task_id;
    var scores = task.platforms.map(function(p){
      return '<div class="dscore" style="--c:var(--' + p.harness.toLowerCase() + ')">'
        + '<small>' + esc(p.harness) + ' · ' + esc(p.scorecard || '') + '</small>'
        + '<b>' + fmt(p.score_p1) + '</b> <span>/ ' + fmt(p.score_p2) + '（审阅一 / 二）</span>'
        + '<span>有效权重 ' + fmt(p.available_weight, 1) + ' · ' + esc(p.status) + '</span>'
        + (p.not_scorable_reason
            ? '<span>不可评：' + esc(p.not_scorable_reason) + '</span>'
            : '')
        + (p.penalty && p.penalty.points
            ? '<span>原始 ' + fmt(p.raw_score) + ' · 过程扣分 −' + fmt(p.penalty.points, 1) + '</span>'
            : '')
        + '</div>';
    }).join('');
    document.getElementById('dialogScores').innerHTML = scores;

    var html = '<h4>题面</h4><p>' + esc(task.query || '（无题面）') + '</p>';
    task.platforms.forEach(function(p){
      html += '<h4>' + esc(p.harness) + ' · 逐维度</h4>'
        + '<div class="scroll"><table class="grid compact"><thead><tr>'
        + '<th>维度</th><th>权重</th><th>归属</th><th>Judge共识</th><th>Validator</th>'
        + '<th>上限</th><th>最终</th><th>来源</th><th>状态</th></tr></thead><tbody>'
        + p.dimensions.map(function(d){
            return '<tr><th class="row">' + esc(d.cn) + '</th><td>' + fmt(d.weight, 0) + '</td>'
              + '<td class="left">' + esc(d.ownership) + '</td><td>' + fmt(d.judge) + '</td>'
              + '<td>' + fmt(d.validator) + '</td><td>' + fmt(d.cap) + '</td>'
              + '<td><b>' + fmt(d.final) + '</b></td><td class="left">' + esc(d.source) + '</td>'
              + '<td class="left">' + esc(d.status) + '</td></tr>';
          }).join('')
        + '</tbody></table></div>';
      var notes = p.dimensions.filter(function(d){ return d.evidence || d.note; });
      if (notes.length){
        html += '<h4>' + esc(p.harness) + ' · Validator 说明</h4>'
          + notes.map(function(d){
              return '<p><b>' + esc(d.cn) + '</b>：' + esc(d.evidence || d.note) + '</p>';
            }).join('');
      }
      if (p.hardgates && p.hardgates.length){
        html += '<h4>' + esc(p.harness) + ' · HardGate</h4>'
          + p.hardgates.map(function(g){
              return '<p><b>' + esc(g.level) + ' · ' + esc(g.label) + '</b>（' + esc(g.agreement)
                + ' · 提出方 ' + esc(g.proposed_by) + '，' + esc(g.decision) + '）<br>'
                + (g.decision_label ? '<b>人工决定：' + esc(g.decision_label) + '</b>'
                    + (g.reviewer ? '（审核人 ' + esc(g.reviewer) + '）' : '')
                    + '<br>' : '')
                + (g.effect ? '<b>处理效果：</b>' + esc(g.effect) + '<br>' : '')
                + (g.review_note ? '<b>审核备注：</b>' + esc(g.review_note) + '<br>' : '')
                + '<b>主裁判（J1）' + (g.j1_proposed ? '提出' : '未提出') + '</b>：'
                + esc(g.j1_reason) + '<br>'
                + '<b>辅裁判（J2）' + (g.j2_proposed ? '提出' : '未提出') + '</b>：'
                + esc(g.j2_reason) + '<br>'
                + '<span>正式裁决理由：' + esc(g.reason) + '</span></p>';
            }).join('');
      }
      if (p.quotes && p.quotes.length){
        html += '<h4>' + esc(p.harness) + ' · 证据摘录</h4>'
          + p.quotes.map(function(q){
              return '<div class="quote">' + esc(q.quote)
                + '<small>' + esc(q.type) + ' · ' + esc(q.locator)
                + ' · 被引用 ' + q.cited + ' 次</small></div>';
            }).join('');
      }
      html += processSection(p);
    });
    document.getElementById('dialogContent').innerHTML = html;
  }

  function processSection(p){
    var plan = p.plan || {};
    var reasoning = p.reasoning || {};
    var approvals = p.approvals || [];
    var agents = p.agents || {};
    if (!plan.has_plan && !(reasoning.block_count > 0) && !approvals.length) return '';
    var body = '';
    if (plan.has_plan){
      var items = plan.items || [];
      body += '<p><b>计划</b>（来源 ' + esc(plan.source) + ' · ' + (plan.item_count || 0)
        + ' 项 · 快照 ' + (plan.snapshots || 0) + ' 次）</p>';
      if (items.length){
        body += '<ol class="plan">' + items.map(function(it){
          return '<li>' + esc(it.content)
            + (it.status ? '<small>[' + esc(it.status) + ']</small>' : '') + '</li>';
        }).join('') + '</ol>';
      }
      if ((plan.item_count || 0) > items.length){
        body += '<p>（仅显示前 ' + items.length + ' 项，其余见结果明细表）</p>';
      }
      if (plan.snapshots <= 1 && items.length){
        body += '<p><small>计划只被写入一次，其中的 pending 可能只是没有回头更新，'
          + '不代表未执行；故未据此扣分。</small></p>';
      }
    } else {
      body += '<p>本次运行没有产出计划产物。</p>';
    }
    if (reasoning.block_count > 0){
      body += '<p><b>思考</b>（' + reasoning.block_count + ' 块 · ' + reasoning.chars
        + ' 字符；全文见结果明细表 10_思考与计划轨迹）</p>'
        + '<pre class="trace">' + esc(reasoning.excerpt || '') + '</pre>';
    }
    if (approvals.length){
      body += '<p><b>审批请求</b></p>' + approvals.map(function(a){
        return '<p><code>' + esc(a.tool) + '</code> ' + esc(a.reason) + '</p>';
      }).join('');
    }
    body += '<p><b>子 Agent</b>：' + (agents.subagent_count || 0) + ' 个 —— '
      + esc(agents.basis || '') + '</p>';
    // 子 Agent 的 token / 工具 / skill 明细。父会话的量在「客观度量」里；
    // 这里只展开子会话，效率口径是两者合计。
    if ((agents.items || []).length){
      var t = agents.tokens || {};
      body += '<p><small>子 Agent 合计：总Token ' + esc(String(t.total == null ? '-' : t.total))
        + ' · 可计费 ' + esc(String(agents.billable_tokens == null ? '-' : agents.billable_tokens))
        + ' · 工具调用 ' + esc(String(agents.tool_calls == null ? '-' : agents.tool_calls))
        + ' 次 · 耗时 ' + esc(String(agents.seconds == null ? '-' : agents.seconds)) + ' 秒</small></p>';
      body += '<table class="grid"><thead><tr><th>子Agent</th><th>耗时(秒)</th>'
        + '<th>输入</th><th>输出</th><th>缓存读</th><th>总Token</th>'
        + '<th>工具</th><th>Skill</th></tr></thead><tbody>';
      agents.items.forEach(function(it){
        body += '<tr><td>' + esc(it.label || it.id || '') + '</td>'
          + '<td>' + esc(it.seconds == null ? '' : String(it.seconds)) + '</td>'
          + '<td>' + esc(it.input_tokens == null ? '' : String(it.input_tokens)) + '</td>'
          + '<td>' + esc(it.output_tokens == null ? '' : String(it.output_tokens)) + '</td>'
          + '<td>' + esc(it.cached_read_tokens == null ? '' : String(it.cached_read_tokens)) + '</td>'
          + '<td>' + esc(it.total_tokens == null ? '' : String(it.total_tokens)) + '</td>'
          + '<td>' + esc((it.tool_call_count == null ? '' : String(it.tool_call_count))
            + '：' + ((it.tool_names || []).join('、'))) + '</td>'
          + '<td>' + esc((it.skills || []).join('、')) + '</td></tr>';
        // 逐次工具调用：和父会话一样的粒度。入参/返回是摘录，全文在报告的
        // 「12_子Agent工具调用明细」表里。没有这一层就只能看到「调了 28 次」，
        // 看不到那 28 次里有多少撞在同一个错误上。
        var calls = it.tool_calls || [];
        if (calls.length){
          var fails = calls.filter(function(c){
            return (c.error_excerpt || '').length || /失败|fail|error|timeout|未完成/i.test(c.status || '');
          }).length;
          body += '<tr class="sub-tools"><td colspan="8"><details>'
            + '<summary>逐次工具调用 ' + calls.length + ' 次'
            + (fails ? '（失败 ' + fails + '）' : '') + '</summary>'
            + '<table class="grid inner"><thead><tr><th>序</th><th>工具</th>'
            + '<th>状态</th><th>入参摘录</th><th>返回摘录</th></tr></thead><tbody>';
          calls.forEach(function(c){
            body += '<tr><td>' + esc(String(c.seq == null ? '' : c.seq)) + '</td>'
              + '<td>' + esc(c.name || '') + '</td>'
              + '<td>' + esc(c.status || '') + '</td>'
              + '<td><code>' + esc(c.args_excerpt || '') + '</code></td>'
              + '<td><code>' + esc(c.result_excerpt || '')
                + (c.error_excerpt ? ' ⚠ ' + esc(c.error_excerpt) : '') + '</code></td></tr>';
          });
          body += '</tbody></table></details></td></tr>';
        }
      });
      body += '</tbody></table>';
    } else if ((agents.subagent_count || 0) > 0){
      body += '<p><small>子 Agent 明细未采集（工作簿里没有子会话用量），'
        + '合计口径因此只含父会话。</small></p>';
    }
    return '<h4>' + esc(p.harness) + ' · 过程轨迹</h4>'
      + '<details class="process"><summary>展开思考与计划</summary>' + body + '</details>';
  }

  function open(taskId){
    var task = byId[taskId];
    if (!task) return;
    current = taskId;
    render(task);
    if (typeof dialog.showModal === 'function') dialog.showModal();
    else dialog.setAttribute('open', '');
  }
  function step(delta){
    if (!current) return;
    var ids = tasks.filter(function(t){ return byId[t.task_id]; }).map(function(t){ return t.task_id; });
    var index = ids.indexOf(current) + delta;
    if (index < 0) index = ids.length - 1;
    if (index >= ids.length) index = 0;
    open(ids[index]);
  }
  cards.forEach(function(card){
    card.addEventListener('click', function(){ open(card.dataset.task); });
    card.addEventListener('keydown', function(e){
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); open(card.dataset.task); }
    });
  });
  document.getElementById('prevTask').addEventListener('click', function(){ step(-1); });
  document.getElementById('nextTask').addEventListener('click', function(){ step(1); });
  dialog.querySelector('.close').addEventListener('click', function(){ dialog.close(); });
  dialog.addEventListener('keydown', function(e){
    if (e.key === 'ArrowLeft') step(-1);
    if (e.key === 'ArrowRight') step(1);
  });
})();
"""


# --------------------------------------------------------------------------
# Assembly
# --------------------------------------------------------------------------

# --- P0 / P1 / P2 三视角（「测评优化事项汇总」第 2 条） -----------------------
#: 三视角报告样式表的类名前缀容器。三视角样式表里的 ``.card`` / ``.grid`` /
#: ``.hero`` 等与主报告同名但含义不同，直接内联会互相改色，所以先给它套一层
#: 作用域再统一加前缀。
_THREE_VIEW_SCOPE = "tv3"


def _scope_three_view_css(css: str) -> str:
    """把 ``report_three_views`` 的样式表限定在 ``.tv3`` 之内。

    机械做法：普通规则的选择器加 ``.tv3 `` 前缀；``@media`` / ``@supports`` 这类
    分组规则原样保留、只把**内层**选择器加前缀；``@keyframes`` / ``@font-face``
    不加（关键帧名与字体名不是选择器）。``:root`` / ``html`` 改写成 ``.tv3`` 本身，
    否则三视角自己的 CSS 变量（``--ink`` 等）根本落不到包裹层上。
    """
    import re as _re

    css = _re.sub(r"/\*.*?\*/", "", css, flags=_re.S)
    out: list[str] = []
    stack: list[bool] = []
    seg = ""
    for ch in css:
        if ch == "{":
            selector = seg.strip()
            seg = ""
            if selector.startswith("@"):
                grouped = bool(_re.match(r"@(media|supports|container|layer)\b", selector))
                parent = stack[-1] if stack else True
                stack.append(parent and grouped)
                out.append(selector + "{")
            else:
                here = stack[-1] if stack else True
                if here and selector:
                    parts = []
                    for part in selector.split(","):
                        part = part.strip()
                        if not part:
                            parts.append(part)
                        elif part in (":root", "html"):
                            parts.append("." + _THREE_VIEW_SCOPE)
                        else:
                            parts.append(f".{_THREE_VIEW_SCOPE} {part}")
                    scoped = ", ".join(parts)
                else:
                    scoped = selector
                out.append(scoped + "{")
        elif ch == "}":
            out.append(seg)
            seg = ""
            if stack:
                stack.pop()
            out.append("}")
        else:
            seg += ch
    out.append(seg)
    return "".join(out)


def _build_three_view_model(results: EvalResults):
    """Build the P0 / P1 / P2 model, or ``None`` when it cannot be assembled.

    三视角是附加结论页；它算不出来只应让这一页降级，绝不允许把主报告带崩。
    """
    try:
        from eval_suite.report import manual_fixes as _MF
        from eval_suite.report import three_views as _TV

        return _TV.build_model(results, _MF.load([]))
    except Exception as exc:  # noqa: BLE001
        print(f"  ⚠ 三视角模型构建失败（不影响主报告）：{exc}")
        return None


def _three_view_section(model) -> str:
    """Render the whole P0 / P1 / P2 report body (scoped) for the 三视角 tab."""
    if not model:
        return (
            '<article class="card pad"><div class="kicker">P0 / P1 / P2</div>'
            "<h3>三视角不可用</h3><p class='muted'>本批未能从冻结结果装配 "
            "P0 / P1 / P2 三视角模型（缺少可用的双视角评分网格），"
            "维度明细仍可在「总览」「平台对比」等页签查看。</p></article>"
        )
    try:
        from eval_suite.report import report_three_views as _RH3

        inner = "".join([
            _RH3._kpis(model),
            _RH3._scoreboard(model),
            _RH3._matrix(model),
            _RH3._views_tabs(model),
            _RH3._p0p1_section(model),
            _RH3._hardgate_section(model),
            _RH3._tfp_section(model),
            _RH3._manual_section(model),
            _RH3._method_section(model),
            _RH3._limitations(model),
        ])
        return (
            f"<style>{_scope_three_view_css(_RH3.CSS)}</style>"
            f'<div class="{_THREE_VIEW_SCOPE}">{inner}</div>'
            f"<script>{_RH3.JS}</script>"
        )
    except Exception as exc:  # noqa: BLE001
        print(f"  ⚠ 三视角页面渲染失败（不影响主报告）：{exc}")
        return (
            '<article class="card pad"><h3>三视角渲染失败</h3>'
            f'<p class="muted">{_esc(exc)}</p></article>'
        )


def render_html(results: EvalResults) -> str:
    order = platform_order(results)
    head = headline(results)
    tasks = _task_payload(results, order)
    manual = manual_fix_summary(results)

    meta_chips = [
        _chip(f"批次 {results.batch_id}", "var(--violet)"),
        _chip(f"批次时点 {results.batch_as_of or '—'}"),
        _chip(f"题目 {len({r.task_id for r in results.records})}"),
        _chip(f"运行 {len(results.records)}"),
        _chip(f"评分卡 ARCH 9 维度"),
        _chip(f"Judge 提示词 {results.prompt_version or '—'}"),
        _chip(f"协议 {config.PROTOCOL_VERSION}"),
        _chip(f"效率公式 {config.EFFICIENCY_FORMULA_ID}"),
    ]
    if manual:
        meta_chips.insert(1, _chip("人工修正版", "var(--amber)"))

    tv_model = _build_three_view_model(results)
    lens_rows = []
    if tv_model:
        for view in ("P0", "P1", "P2"):
            info = (tv_model.get("views") or {}).get(view) or {}
            top = next(
                (r for r in (info.get("rows") or []) if r.get("rank") == 1), None
            )
            if not top:
                continue
            lens_rows.append(
                f'<div class="hero-lens-row" style="--c:{harness_accent(str(top["harness"]))}">'
                f'<small>{_esc(info.get("title") or view)}</small>'
                f'<b>{_esc(top["harness"])} · {_num(top.get("final"))}</b></div>'
            )
    else:
        for perspective in PERSPECTIVES:
            row = next((r for r in summary_rows(results, perspective) if r.get("排名") == 1), None)
            if not row:
                continue
            lens_rows.append(
                f'<div class="hero-lens-row" style="--c:{harness_accent(str(row["平台"]))}">'
                f'<small>{_esc(PERSPECTIVE_TITLE[perspective])}</small>'
                f'<b>{_esc(row["平台"])} · {_num(row.get("正式平均分"))}</b></div>'
            )

    lead = (
        f"本轮以 {len({r.task_id for r in results.records})} 道题 × {len(order)} 个平台共 "
        f"{len(results.records)} 次运行，对同一批冻结 trace 用双 Judge 匿名打分，"
        f"并按 P0 / P1 / P2 三视角分别归一（统一扣除任务级失败补跑分）。全部图形为内联 SVG，全部结论由脚本从冻结结果推导。"
    )
    if manual:
        lead += " 本版已回读两份人工修正表（06 分歧裁决、07 HardGate 裁决），并在原自动分上重新归一；原自动结果未被覆盖。"
    p2_lens = ("含效率，按可用权重归一"
               if _perspective_includes_efficiency(results, "P2")
               else "排除效率，统一覆盖")

    body = f'<section class="view active" id="threeviews">{_three_view_section(tv_model)}</section>' + _md_bold("".join([
        f'<section class="view" id="overview">{_overview_view(results, order)}</section>',
        f'<section class="view" id="platforms">{_platforms_view(results, order)}</section>',
        f'<section class="view" id="listwise">{_listwise_view(results, order)}</section>',
        f'<section class="view" id="tasks">{_tasks_view(results, order)}</section>',
        f'<section class="view" id="layer2">{_layer2_view(results, order)}</section>',
        f'<section class="view" id="layer3">{_layer3_view(results, order)}</section>',
        f'<section class="view" id="metrics">{_metrics_view(results, order)}</section>',
        f'<section class="view" id="cost">{_cost_view(results, order)}</section>',
        f'<section class="view" id="method">{_method_view(results)}</section>',
    ]))

    tab_buttons = "".join(
        f'<button role="tab" data-view="{key}" aria-selected="{"true" if index == 0 else "false"}">'
        f"{_esc(label)}</button>"
        for index, (key, label) in enumerate(VIEWS)
    )

    payload = json.dumps(
        {"order": order, "tasks": tasks},
        ensure_ascii=False,
        default=str,
    ).replace("</", "<\\/")

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="light">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Harness 对比评测报告 {_esc(results.batch_id)}{' · 人工修正版' if manual else ''}</title>
<script>document.documentElement.className += ' js';</script>
<style>{CSS}</style>
</head>
<body>
<div class="progress" id="progress"></div>
<header class="topbar"><div class="shell top-inner">
<div class="brand"><span class="mark">H</span><span>Harness 对比评测
<small>{_esc(" · ".join(order))}</small></span></div>
<nav class="tabs" role="tablist">{tab_buttons}</nav>
<div class="tools"><button id="themeBtn" type="button">◐ 主题</button>
<button id="printBtn" type="button">打印</button></div>
</div></header>

<div class="shell">
<section class="hero">
<div class="eyebrow">Harness comparison · {_esc(results.batch_id)}</div>
<h1>{_esc(" / ".join(order))} 全链路实测对比
<span>同一批 trace、双 Judge 匿名打分、P0 / P1 / P2 三视角并列保留</span></h1>
<p class="lead">{_esc(lead)}</p>
<div class="chips">{"".join(meta_chips)}</div>
<div class="hero-note">
<div class="hero-lenses">{"".join(lens_rows)}</div>
<p>三视角并列展示：P0 用平台自身全部可评维度、P1 用同题各平台共同可评维度、
P2 在 P1 的共同维度上排除执行效率；三者统一扣除任务级失败补跑（TFP）分，原始均分与扣分分开列示。
维度明细（冻结双视角口径）保留在后续页签，供逐题、逐维复核。</p>
</div>
</section>

<main>{body}</main>

<footer class="page">
<span>本报告由 eval_suite 自动生成 · 全部图形为内联 SVG，无外部依赖</span>
<span>批次 {_esc(results.batch_id)} · 生成时间 {_esc(results.generated_at)}</span>
</footer>
</div>

<dialog id="taskDialog">
<div class="dialog-head">
<div><div class="kicker" id="dialogKicker"></div><h2 id="dialogTitle"></h2></div>
<div class="dialog-actions">
<button class="dialog-nav" id="prevTask" type="button">← 上一题</button>
<button class="dialog-nav" id="nextTask" type="button">下一题 →</button>
<button class="close" type="button" aria-label="关闭">×</button>
</div></div>
<div class="dialog-body">
<div class="dialog-scores" id="dialogScores"></div>
<div id="dialogContent"></div>
</div>
</dialog>

<script id="report-data" type="application/json">{payload}</script>
<script>{SCRIPT}</script>
</body>
</html>
"""
    # 表头对齐到同列内容（数值列右对齐、标签列左对齐）；见对齐函数说明。
    from eval_suite.report.report_three_views import align_table_headers
    return align_table_headers(doc)


def write_html(results: EvalResults, path: Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_html(results), encoding="utf-8")
    return path
