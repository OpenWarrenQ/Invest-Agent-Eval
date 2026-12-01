"""Layer 2 两个公式的**唯一渲染口径**（Excel 17 表与 HTML 过程质量页共用）。

过程分公式（§12.2—§12.4）由 :mod:`eval_suite.layer2.process_quality` 在算分时生成
``formula`` 字典（含符号式、代入式与得分）。合成公式（九维里的 L2 最终分）
由这里根据 ``DimensionScore`` 的四条字段拼出来。

**不在这里重新算分**：只把已经算好的数写成可读的式子。报告层自己乘一遍，
改权重时就会造出「式子写 50/50、分数却是 60/40」这类看不出错的错。
"""
from __future__ import annotations

from typing import Any, Mapping

from eval_suite.core import config


def _num(value: Any) -> str:
    if value is None:
        return "—"
    return f"{float(value):g}"


def formula_text(formula: Mapping[str, Any] | None, *, empty: str = "—") -> str:
    """过程分公式与代入值。``formula`` 缺失时返回 ``empty``，不编一个式子。"""
    if not isinstance(formula, Mapping) or not formula:
        return empty
    substitution = str(formula.get("substitution") or "").strip()
    expression = str(formula.get("expression") or "").strip()
    score = formula.get("score")
    note = str(formula.get("note") or "").strip()
    if substitution:
        head = substitution if score is None else f"{substitution} = {_num(score)}"
    else:
        head = expression or empty
    return f"{head}（{note}）" if note else head


def blend_text(
    *,
    judge: Any,
    process: Any,
    final: Any,
    source: str,
    note: str = "",
) -> str:
    """九维 L2 最终分的合成式。按 ``final_source`` 如实描述，不含褒贬。"""
    wj = float(config.LAYER2_BLEND_JUDGE)
    wp = float(config.LAYER2_BLEND_PROCESS)
    source = str(source or "")
    if source == "layer2_blend" and judge is not None and process is not None:
        text = (f"{wj:.2f} × Judge {_num(judge)} + {wp:.2f} × 过程 {_num(process)}"
                f" = {_num(final)}")
    elif source == "layer2_process":
        text = f"过程分独定 {_num(final)}（Judge 未给有效分，不参与合成）"
    elif source == "judge_proxy":
        text = f"Judge 代理 {_num(final)}（过程分未出分，不参与合成）"
    elif source == "excluded_by_policy":
        text = "本视角政策排除，不参与合计"
    elif source == "not_scored" or final is None:
        text = "无最终分（两条来源都没有有效值）"
    else:
        text = f"最终 {_num(final)}（来源 {source}）"
    if note:
        text = f"{text}；{note}"
    return text


def weighted_contribution(weight: Any, final: Any, *, source: str = "") -> float | str:
    """该维度对百分制总分的贡献 = 权重（百分点）× 终分（0—5）/ 5。

    不是"再算一个分"：它只是把已经进总分的量摊开给读者看，三项相加即为
    Layer 2 在九维总分里的占比。终分缺失或政策排除时返回带原因的「—」，
    留空会被读成漏数、写 0 会被读成"这维没贡献任何分"。
    """
    if str(source) == "excluded_by_policy":
        return "—（本视角政策排除）"
    if weight is None or final is None:
        return "—"
    return round(float(weight) * float(final) / 5.0, 2)


def dimension_total(final: Any) -> float | str:
    """0—5 分换算成 0—100，便于与正式分对照（四舍五入到两位）。

    返回数字而不是字符串：这一列要能在 Excel 里排序、求平均；缺分时返回
    ``—``，因为留空会被读成「漏数」，而 0 会被读成「这条得零分」。
    """
    if final is None:
        return "—"
    return round(float(final) * 20, 2)
