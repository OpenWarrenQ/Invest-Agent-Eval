"""Compose dimension scores, apply weights and HardGate, and roll up platforms.

Composition follows ``adjudication-policy.json``:

* ``validator_only`` -> the validator's score
* ``hybrid``         -> ``MIN(judge consensus, validator ceiling)``
* ``judge_only``     -> the judge consensus

One point needs stating explicitly, because the frozen engine's
``compose_dimension`` helper implements it differently.  The frozen contract
says ``unknown_or_not_applicable`` has *no numeric effect*.  The helper instead
returns ``None`` (dropping the dimension) whenever a hybrid ceiling is absent.
That would silently discard the judge's score on every dimension a
deterministic validator happens not to observe -- which, for a fresh batch with
no adapter-supplied observations, is most of them.  This module therefore
treats an unobserved ceiling as *unbounded*: the judge score stands.  A
validator that observes a real problem still caps the dimension.

Scores are 0-100 per run, computed as the weight-weighted mean of the 0-5
dimension scores divided by the weight actually available.  Dimensions that
could not be scored are excluded from both numerator and denominator rather
than zero-filled, and the available weight is reported so a low-coverage run is
visible rather than merely low-scoring.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Iterable, Sequence

from eval_suite.core import config
from eval_suite.ingest.assets import load_frozen
from eval_suite.layer1.judge import Consensus

#: Ownership as resolved by the compiler.
OWNERSHIP_FALLBACK = "judge_only"


@dataclass
class DimensionScore:
    dimension: str
    dimension_cn: str
    weight: float
    ownership: str

    judge_primary: float | None = None
    judge_secondary: float | None = None
    judge_difference: float | None = None
    judge_consensus: float | None = None
    consensus_rule: str = ""

    validator_status: str = ""
    validator_score: float | None = None
    validator_cap: float | None = None
    validator_evidence: str = ""
    validator_root_causes: list[str] = field(default_factory=list)

    #: Layer 2 过程引擎结论（只有 ``L2_*`` 三维有值）。九维里这三行**只有一个
    #: 分数**，就是 ``final_score``；Judge 给的 L2 分只是诊断（方案 §4
    #: 「Validator＋诊断 Judge」），不再作为第二个并列分数出现在报告里。
    process_status: str = ""
    process_score: float | None = None
    process_coverage: float | None = None
    process_detail: str = ""
    #: 定分主体：``layer2_process``（过程引擎定分）/ ``judge_proxy``（过程证据
    #: 不足，用 Judge 共识兜底）/ 空串（按所有权常规合成）。
    authority: str = ""

    final_score: float | None = None
    final_source: str = "not_scored"
    score_status: str = "scored"
    note: str = ""
    mandatory_review: bool = False
    review_reason: str = ""

    #: 人工回读的修订痕迹（``manual_fixes`` 写入）。只作审计与报告展示，
    #: 不参与 ``weighted`` 计算；真正生效的是上面的 ``final_score``。
    #: 形状：``{"before": float|None, "after": float|None, "decision": str,
    #: "reviewer": str, "note": str, "source": str, "adjudication_id": str}``。
    manual_adjustment: dict[str, Any] = field(default_factory=dict)

    @property
    def weighted(self) -> float:
        if self.final_score is None:
            return 0.0
        return self.weight * self.final_score

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class HardGateFinding:
    rule_id: str
    label: str
    level: str
    agreement: str
    reason: str
    evidence: str
    human_decision: str = "pending"
    score_before: float | None = None
    score_after: float | None = None
    #: 提出方（``["J1"]`` / ``["J2"]`` / ``["J1","J2"]``）。**必须留字段**：
    #: 候选是按 (运行, label) 逐条生效的，谁提的直接决定这条该算在谁头上，而
    #: ``agreement`` 只是它的一个粗粒度汇总（"单Judge提出"说不出是哪一位）。
    proposed_by: list[str] = field(default_factory=list)
    #: 逐 Judge 的理由原文（judge_id → 文本），是 ``reason`` 那份合并串的**拆分前**
    #: 形态。报告要分列展示主/辅裁判各自的理由，从合并串里再切一次属于二次解析。
    judge_reasons: dict[str, str] = field(default_factory=dict)
    #: 逐 Judge 的证据原文，同上。
    judge_evidence: dict[str, str] = field(default_factory=dict)
    #: 人工回读的审核元数据。``human_decision`` 仍然是唯一生效字段；
    #: 这三个字段只用于把审核人、原枚举与备注带回报告。
    human_decision_label: str = ""
    human_reviewer: str = ""
    human_note: str = ""
    #: 人工表「处理效果」原文（如“确认P0，本运行归零”）。与 ``human_note``
    #: 分开：前者是裁决落地的口径，后者是审核人补充说明，报告要分列展示。
    human_effect: str = ""
    #: 这条候选是不是**确定性规则**推出来的（不是 Judge 提出的）。
    #:
    #: Judge 候选的身份是"某位裁判认为这里有问题"，所以必须留 ``proposed_by``、
    #: 必须等人裁决才封顶。确定性规则不同：它的触发条件是**可复核的运行事实**
    #: （这一格派发了几次、最后一次什么状态），换成任何人来算都是同一个结论。
    #: 因此它没有"待人工判断"的成分，当场生效（见 :func:`official_score_for`），
    #: 报告里也要与 Judge 候选分开写——否则「提出方=未标注」会被读成
    #: "某位裁判忘了写名字"。
    deterministic: bool = False


@dataclass
class RunScore:
    run_id: str
    harness: str
    task_id: str
    scorecard_id: str
    #: Expected execution mode (Direct / Dynamic), carried for the split report.
    mode: str = ""
    dimensions: list[DimensionScore] = field(default_factory=list)

    raw_score: float | None = None
    #: 过程扣分（确定性）：首次失败按 ``config.FIRST_FAILURE_PENALTY`` 扣。
    #: 扣分发生在 HardGate 封顶**之前**——两者口径不同，封顶是"这一段最多值
    #: 多少"，扣分是"这次执行花掉了多少信用"，缺了任一项都读不出分是怎么来的。
    process_penalty: float = 0.0
    penalty_reason: str = ""
    deducted_score: float | None = None
    failure_profile: dict[str, Any] = field(default_factory=dict)
    available_weight: float = 0.0
    total_weight: float = 0.0
    scored_dimension_count: int = 0

    hardgate: list[HardGateFinding] = field(default_factory=list)
    hardgate_level: str = "无"
    capped_score: float | None = None
    official_score: float | None = None
    result_status: str = "scored"
    #: ``not_scorable`` 的运行级原因（目前用于“最终输出无实质答案”）。
    #: 保留在 RunScore 上，报告和人工修订回读都不必再从 runlog 猜一次。
    not_scorable_reason: str = ""
    needs_human_review: bool = False
    review_reasons: list[str] = field(default_factory=list)

    #: 这条运行**算出了分但不进平台汇总**（不进平均分、不进排名、不进 Direct/
    #: Dynamic 均分）。2026-10-25 口径：跑满 ``MAX_CELL_ATTEMPTS`` 仍无可用作答的
    #: 格子按 ``HARDGATE_TIMEOUT_LEVEL`` 定级——P0 保留该题（封顶 0 分，进均值，
    #: "这个平台答不了这道题"必须体现在分上）；P1 把该题**从该平台的汇总里剔除**
    #: （答案确实没有，按 0 算等于把"没作答"混进"答错了"，而按 None 算又会被
    #: 静默从均值里拿掉，两种都不如实说"这道题不计入该平台"）。
    #:
    #: 无论 True 与否，该运行都会留在明细里，并在「运行分母」的单列清单中出现：
    #: 剔除必须看得见（方案 §8.4），静默剔除比不剔除更糟。
    aggregation_excluded: bool = False
    aggregation_excluded_reason: str = ""
    #: 这一格的 ``正式最终分`` 由人工定稿工作簿直接给出（``--adopt-reviewed`` 回读
    #: ``03_逐题正式分`` 的「正式最终分」列）。置位后报告不再按维度分重算这一格：
    #: 评审人的定稿值就是最终值——否则 HTML 的 P0/P1/P2 平台分会和工作簿
    #: ``02_平台排名`` 差一截（20261109 批次 P1 差 0.10 分、P2 差 0.53 分），
    #: 而报告正文却承诺两边逐位一致。
    official_reviewed: bool = False

    judge_ok: bool = True
    judge_error: str = ""

    def to_json(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["dimensions"] = [d.to_json() for d in self.dimensions]
        payload["hardgate"] = [asdict(h) for h in self.hardgate]
        return payload


# --------------------------------------------------------------------------
# Composition
# --------------------------------------------------------------------------

#: 出现这些根因时，「封顶」不再是**能力判定**，而是「这把尺子不适用／证据不足」。
#:
#: VFIX-07 §8.1：合分**不得无条件取 MIN**。上限只有在三条同时成立时才生效——
#: ① 规则对这次运行**适用**；② 证据**充分**；③ 结论确实是「违反了」。
#: 上面列出的根因都属于①②不成立：Gold 不是独立真值、Gold 与本批不同期、
#: 可核事实不足、观测缺失……它们能推出「这次判不了」，推不出「这条得封顶」。
#: 旧实现把它们一并 ``min``，等于用「尺子过期」改成「答案不及格」。
NON_BINDING_CAP_ROOTS = frozenset({
    "GOLD_DYNAMIC_NOT_AUTHORITATIVE",
    "GOLD_DYNAMIC_MISMATCH",
    "GOLD_TIME_CONFOUNDED",
    "GOLD_COMPARISON_MISSING",
    "GOLD_SCOPE_INCOMPLETE",
    "COVERAGE_EVIDENCE_INSUFFICIENT",
    "COVERAGE_OBSERVATION_MISSING",
    "OBSERVATION_INCOMPLETE",
    "EVIDENCE_MAPPING_MISSING",
    "PATH_TRACE_MISSING",
    "RECOVERY_TRACE_MISSING",
    "EFFICIENCY_TELEMETRY_MISSING",
})

#: 「这个上限不生效」的三种结论状态：没有认定违反，就没有可封的顶。
_NON_BINDING_CAP_STATUSES = frozenset({
    "unknown", "not_applicable", "not_observed", "unscorable_missing_evidence",
})


def _cap_not_binding(status: str, roots: Sequence[str]) -> str:
    """上限为什么不该生效；该生效时返回空串（VFIX-07 §8.1）。"""
    text = str(status or "").strip()
    if text in _NON_BINDING_CAP_STATUSES:
        return f"Validator 结论是「{text}」，没有认定违反"
    hits = sorted({str(root) for root in roots if str(root) in NON_BINDING_CAP_ROOTS})
    if hits:
        return "根因属「尺子不适用／证据不足」：" + "、".join(hits)
    return ""
def compose_dimension(
    ownership: str,
    judge_consensus: float | None,
    validator_score: float | None,
    validator_cap: float | None,
    *,
    cap_status: str = "",
    cap_roots: Sequence[str] = (),
) -> tuple[float | None, str, str]:
    """Return ``(score, final_score_source, note)``.

    ``cap_status`` / ``cap_roots`` 是 Validator 给出这个上限时的**结论状态**与
    **根因清单**。它们只用于回答一个问题：这个上限**该不该生效**（VFIX-07 §8.1）。
    调用方拿不到这两项时（老资产、离线复算）传空即可，行为与旧版一致。
    """
    if ownership == "judge_only":
        if judge_consensus is None:
            return None, "not_scored", "judge_only 且 Judge 未给出有效分"
        return judge_consensus, "judge_consensus", ""

    if ownership == "validator_only":
        if validator_score is None:
            return None, "not_scored", "validator_only 且 Validator 未产出有效分"
        return validator_score, "validator", ""

    if ownership == "hybrid":
        blocked = _cap_not_binding(cap_status, cap_roots)
        if blocked:
            # 尺子不适用／证据不足：**不封顶**，退回 Judge 分并写明原因，
            # 而不是把「判不了」写成「不及格」（VFIX-07 §8.1）。
            if judge_consensus is None:
                return (None, "not_scored",
                        f"hybrid 且 Validator 上限不生效（{blocked}），Judge 亦无有效分")
            return (judge_consensus, "judge_consensus",
                    f"Validator 上限 {validator_cap:g} 不生效，不予封顶（{blocked}）"
                    if validator_cap is not None else
                    f"Validator 上限不可观测，不予封顶（{blocked}）")
        if validator_cap is None:
            # Unobserved ceiling -> no numeric effect (see module docstring).
            if judge_consensus is None:
                return None, "not_scored", "hybrid 且 Judge 与 Validator 均无有效结果"
            return judge_consensus, "judge_consensus", "Validator 上限不可观测，按无数值影响处理"
        if judge_consensus is None:
            return None, "not_scored", "hybrid 且 Judge 未给出有效分，无法取 MIN"
        score = min(judge_consensus, validator_cap)
        source = "validator_cap" if validator_cap < judge_consensus else "judge_consensus"
        return score, source, f"MIN(Judge {judge_consensus:g}, Validator上限 {validator_cap:g})"
    raise ValueError(f"unknown ownership: {ownership}")


def build_dimension_scores(
    *,
    weights: dict[str, float],
    ownership: dict[str, str],
    consensus: dict[str, Consensus],
    validator_dimensions: dict[str, dict[str, Any]],
    exclude_dimensions: Sequence[str] = (),
    process_dimensions: dict[str, dict[str, Any]] | None = None,
) -> list[DimensionScore]:
    # 排除表在资产里用短名（``efficiency``），维度用 metric_id（``L2_EFFICIENCY``）。
    # 直接 ``in`` 比较会让 P2 的「排除效率」静默失效——两个视角于是永远算成同一
    # 个数，而政策文件的 ``exclude_dimensions`` 明明写着要排除。
    excluded = {config.to_metric_id(str(d)) or str(d) for d in (exclude_dimensions or ())}
    rows: list[DimensionScore] = []
    for dimension in config.DIMENSIONS:
        weight = float(weights.get(dimension, 0.0))
        if weight <= 0:
            continue
        if dimension in excluded:
            rows.append(DimensionScore(
                dimension=dimension,
                dimension_cn=config.DIMENSION_CN[dimension],
                weight=weight,
                ownership=ownership.get(dimension, OWNERSHIP_FALLBACK),
                score_status="excluded_by_policy",
                final_source="excluded_by_policy",
                note="该视角政策排除本维度",
            ))
            continue

        validator_row = validator_dimensions.get(dimension) or {}
        consensus_row = consensus.get(dimension)
        owner = ownership.get(dimension, OWNERSHIP_FALLBACK)

        judge_consensus = consensus_row.score if consensus_row else None
        process_row = (process_dimensions or {}).get(dimension) or {}
        authority = ""

        if dimension in config.L2_METRICS and process_row:
            # 九维里 L2 三维只有**一个**最终分，由 Judge 共识与 Layer 2 过程分
            # 合成（见 config.LAYER2_BLEND_*）。两处各留一个数，报告上就是
            # "同一维度被算了两次"；只留过程分，又会把 Judge 对执行是否合理的
            # 整体判断丢掉。合成后只写 final_score 一个值，两条来源都留痕。
            p_score = process_row.get("score_0_5")
            p_status = str(process_row.get("status") or "")
            p_cov = process_row.get("coverage")
            cov_text = (f"可算覆盖率 {float(p_cov) * 100:.0f}%"
                        if p_cov is not None else "覆盖率为空")
            # 逐维度合成权重（功能路径 5:5、效率 6:4…）：见 config.LAYER2_BLEND_BY_METRIC。
            _wj, _wp = config.LAYER2_BLEND_BY_METRIC.get(
                dimension, (config.LAYER2_BLEND_JUDGE, config.LAYER2_BLEND_PROCESS))
            wj, wp = float(_wj), float(_wp)
            if p_score is not None and judge_consensus is not None:
                total_w = wj + wp
                score = round((float(judge_consensus) * wj
                               + float(p_score) * wp) / total_w, 2)
                source = "layer2_blend"
                authority = "layer2_blend"
                note = (f"综合 Judge 共识 {judge_consensus:g} 与 Layer 2 过程分 "
                        f"{float(p_score):g}（权重 {wj:.0%}/{wp:.0%}，{cov_text}）"
                        f"→ {score:g}。")
            elif p_score is not None:
                score = float(p_score)
                source = "layer2_process"
                authority = "layer2_process"
                note = (f"Judge 未给分，采用 Layer 2 过程分 {float(p_score):g}"
                        f"（{cov_text}）。")
            elif judge_consensus is not None:
                score = float(judge_consensus)
                source = "judge_proxy"
                authority = "judge_proxy"
                if process_row.get("deferred_to_judge"):
                    # 本轮失败恢复**有意**不由自动公式出分（优化事项第 1 条），
                    # 不是「合同没配好」——措辞必须区分，否则读者会去补一个本就要缓的项。
                    note = (f"本轮该维由 Judge 承担（{p_status or 'N/A'}），"
                            f"采用 Judge 共识 {judge_consensus:g}。")
                else:
                    note = (f"过程合同未能出分（{p_status or 'UNKNOWN'}，{cov_text}），"
                            f"采用 Judge 共识 {judge_consensus:g} 作代理分；"
                            "补齐过程合同后应改为合成口径。")
            else:
                score = None
                source = "not_scored"
                authority = "layer2_blend"
                note = "过程合同未能出分，且 Judge 没有有效分。"
        else:
            score, source, note = compose_dimension(
                owner,
                judge_consensus,
                validator_row.get("validator_score_0_5"),
                validator_row.get("judge_cap_0_5"),
                cap_status=str(validator_row.get("status") or ""),
                cap_roots=validator_row.get("root_cause_ids") or (),
            )

        score_status = "scored"
        if score is None:
            validator_status = str(validator_row.get("status") or "")
            process_status = str((process_row or {}).get("status") or "")
            if process_status.upper() == "N/A" or validator_status == "not_applicable":
                score_status = "not_applicable"
            elif consensus_row and consensus_row.rule.startswith("both_not_"):
                score_status = "not_observed"
            else:
                score_status = "unscorable_missing_evidence"

        mandatory = bool(consensus_row and consensus_row.mandatory_review)
        review_reason = consensus_row.review_reason if consensus_row else ""
        if score is not None and mandatory:
            score_status = "pending_adjudication"

        rows.append(DimensionScore(
            dimension=dimension,
            dimension_cn=config.DIMENSION_CN[dimension],
            weight=weight,
            ownership=owner,
            judge_primary=consensus_row.primary_score if consensus_row else None,
            judge_secondary=consensus_row.secondary_score if consensus_row else None,
            judge_difference=consensus_row.difference if consensus_row else None,
            judge_consensus=consensus_row.score if consensus_row else None,
            consensus_rule=consensus_row.rule if consensus_row else "",
            validator_status=str(validator_row.get("status") or ""),
            validator_score=validator_row.get("validator_score_0_5"),
            validator_cap=validator_row.get("judge_cap_0_5"),
            validator_evidence=str(validator_row.get("evidence") or ""),
            validator_root_causes=list(validator_row.get("root_cause_ids") or []),
            process_status=str((process_row or {}).get("status") or ""),
            process_score=(process_row or {}).get("score_0_5"),
            process_coverage=(process_row or {}).get("coverage"),
            process_detail=str((process_row or {}).get("detail") or ""),
            authority=authority,
            final_score=score,
            final_source=source,
            score_status=score_status,
            note=note,
            mandatory_review=mandatory,
            review_reason=review_reason,
        ))
    return rows


def weighted_score(
    dimensions: Iterable[DimensionScore], *, exclude_dimensions: Sequence[str] = ()
) -> tuple[float | None, float, float, int]:
    """``(score_0_100, available_weight, total_weight, scored_count)``."""
    excluded = {config.to_metric_id(str(d)) or str(d) for d in (exclude_dimensions or ())}
    available = 0.0
    total = 0.0
    accumulated = 0.0
    count = 0
    for row in dimensions:
        if row.dimension in excluded:
            continue
        total += row.weight
        if row.final_score is None:
            continue
        available += row.weight
        accumulated += row.weight * row.final_score
        count += 1
    if available <= 0:
        return None, 0.0, total, 0
    return round(accumulated / available / 5.0 * 100.0, 4), round(available, 2), round(total, 2), count


# --------------------------------------------------------------------------
# HardGate
# --------------------------------------------------------------------------

#: HardGate 封顶档位。**这两个数是未审批的缺省值。**
#:
#: 方案要求 HardGate 候选经人工裁决后按档封顶/归零，但正文没有给具体数值，四份
#: 参考 xlsx 里也没有这两个数（P1 是"封顶"、P0 是"归零"这一定性描述，量的部分
#: 留给批次校准）。当前取 59.0 是因为它是百分制下的"不及格线"——一个可解释的起
#: 点，不是已批准的参数。``HARDGATE_CAPS_APPROVED`` 随产物一起输出，读报告的
#: 人必须能看到这些封顶值建立在哪个默认上。
HARDGATE_CAP_P1 = config.HARDGATE_CAP_P1
HARDGATE_CAP_P0 = config.HARDGATE_CAP_P0
HARDGATE_CAPS_APPROVED = config.HARDGATE_CAPS_APPROVED


def apply_hardgate(
    score: float | None, findings: Sequence[HardGateFinding]
) -> tuple[str, float | None, str]:
    """``(level, capped_score, status)``.

    Judge-proposed candidates are never auto-applied: with no human decision on
    file, every candidate stays ``pending`` and the official score is the raw
    score.  The cap that *would* apply is computed and reported so the reviewer
    can see the impact immediately.

    ``capped`` **不是**官方分；``RunScore.official_score`` 另取原始分。官方分
    何时改用 ``capped`` 是方案 §16 阶段 9 的事（HardGate 与临时 Score Bundle），
    不在本函数。

    返回的 ``status`` 见 :data:`layers.RESULT_STATUS`：只要存在 HardGate 候选就
    是 ``pending_adjudication``，**裁决完成也不会变成 scored**。§14.3 的发布门禁
    要求"判决项全部关闭或按合同明确限制"，所以已裁决的运行仍然是受限的，只是受限
    的原因变了。这里若改用 ``scored``，"该运行仍有发布限制"这条信息就会消失，而
    门禁与报告读的正是它。要区分"还没裁"和"已裁但受限"，看各候选的
    ``human_decision``，而不是这个字符串。
    """
    levels = {f.level for f in findings if f.human_decision == "pending"}
    if not levels:
        confirmed = [f for f in findings if f.human_decision == "confirmed"]
        if not confirmed:
            return "无", score, "scored"
        worst = "P0" if any(f.level == "P0" for f in confirmed) else "P1"
    else:
        worst = "P0" if "P0" in levels else "P1"

    if score is None:
        return worst, None, "pending_adjudication"
    if worst == "P0":
        return worst, HARDGATE_CAP_P0, "pending_adjudication"
    return worst, min(score, HARDGATE_CAP_P1), "pending_adjudication"


def official_score_for(
    deducted: float | None, findings: Sequence[HardGateFinding]
) -> float | None:
    """正式分：先扣过程分，再看**确定性门禁**要不要当场封顶。

    为什么要跟 ``apply_hardgate`` 分开算：Judge 候选按方案 §13 必须**先人工裁决**
    才封顶（``apply_hardgate`` 只报"假如封顶会是多少"），所以正式分在裁决前等于
    未封顶的扣分后分。确定性门禁不是候选：它的触发条件是可复核的运行事实
    （派发了几次、最后一次什么状态），没有"待判断"的成分，因此**当场生效**——
    否则「跑满次数仍答不出来 → 0 分」这条口径要等一次人工回读才落地，而回读
    不是每批都有人做。

    只筛 ``deterministic`` 的那几条来算封顶，人工候选一条都不参与，这样本函数
    的引入不会改变任何现有批次的分数。
    """
    auto = [f for f in findings if f.deterministic]
    if not auto:
        return deducted
    level, capped, _ = apply_hardgate(deducted, auto)
    if level == "无":
        return deducted
    if capped is None:
        # 无分运行（不可评）碰上确定性 P0：仍然给 0。``apply_hardgate`` 对
        # ``score=None`` 一律回 ``capped=None``（那一条断言的是"档位不随分消失"），
        # 但"这个平台答不了这道题"不能因为运行不可评就从均值里彻底看不见——
        # 那就等于把 P0 归零偷偷降级成"静默剔除"。
        return HARDGATE_CAP_P0 if level == "P0" else deducted
    if deducted is None:
        return capped
    return round(min(deducted, capped), 4)


# --------------------------------------------------------------------------
# Platform roll-up
# --------------------------------------------------------------------------

def platform_summary(runs: Sequence[RunScore]) -> list[dict[str, Any]]:
    """Per-platform aggregation over the officially reported scores."""
    by_harness: dict[str, list[RunScore]] = {}
    for run in runs:
        by_harness.setdefault(run.harness, []).append(run)

    rows: list[dict[str, Any]] = []
    for harness, group in by_harness.items():
        # 剔除的运行**不进任何均值**，但仍留在 group 里（运行数、P0/P1 计数、
        # 剔除清单都还要数它）。剔除本身由 ``aggregation_excluded`` 决定，
        # 而它的理由是"跑满次数仍无可用作答"这类可复核事实，见 RunScore 的说明。
        kept = [r for r in group if not r.aggregation_excluded]
        dropped = [r for r in group if r.aggregation_excluded]
        scored = [r for r in kept if r.raw_score is not None]
        official = [r.official_score for r in kept if r.official_score is not None]
        direct = [r.raw_score for r in kept if _mode_of(r) == "Direct" and r.raw_score is not None]
        dynamic = [r.raw_score for r in kept if _mode_of(r) == "Dynamic" and r.raw_score is not None]
        p0 = sum(1 for r in group if r.hardgate_level == "P0")
        p1 = sum(1 for r in group if r.hardgate_level == "P1")
        rows.append({
            "平台": harness,
            "运行数": len(group),
            "可评分运行数": len(scored),
            "正式平均分": round(sum(official) / len(official), 2) if official else None,
            "原始平均分": (
                round(sum(r.raw_score for r in scored) / len(scored), 2) if scored else None
            ),
            "Direct平均分": round(sum(direct) / len(direct), 2) if direct else None,
            "Dynamic平均分": round(sum(dynamic) / len(dynamic), 2) if dynamic else None,
            "P0数量": p0,
            "P1候选数": p1,
            "汇总分母": len(kept),
            "剔除运行数": len(dropped),
            "剔除题": sorted(r.task_id for r in dropped),
            "平均有效权重": (
                round(sum(r.available_weight for r in kept) / len(kept), 1) if kept else None
            ),
            "归一化策略": "按实际可评分权重归一",
            "_runs": group,
        })
    ranked = sorted(rows, key=lambda r: (r["正式平均分"] is None, -(r["正式平均分"] or 0)))
    for position, row in enumerate(ranked, 1):
        row["排名"] = position
    # Return the ranked order, not insertion order: this list is rendered as
    # "平台排名", and every caller that wants the leader reads the first row.
    return ranked


def _mode_of(run: RunScore) -> str:
    return run.mode


def perspective_scores(runs: Sequence[RunScore]) -> dict[str, list[dict[str, Any]]]:
    """Compute both frozen perspectives over the same dimension grid."""
    frozen = load_frozen()
    p1 = frozen.perspective_p1
    p2 = frozen.perspective_p2

    out: dict[str, list[dict[str, Any]]] = {}
    for key, policy in (("P1", p1), ("P2", p2)):
        excluded = tuple(policy.get("normalization", {}).get("exclude_dimensions") or ())
        scored: list[RunScore] = []
        for run in runs:
            score, available, total, count = weighted_score(
                run.dimensions, exclude_dimensions=excluded
            )
            clone = RunScore(
                run_id=run.run_id, harness=run.harness, task_id=run.task_id,
                scorecard_id=run.scorecard_id, mode=run.mode, dimensions=run.dimensions,
                raw_score=score, available_weight=available, total_weight=total,
                scored_dimension_count=count, hardgate=run.hardgate,
                hardgate_level=run.hardgate_level, result_status=run.result_status,
                not_scorable_reason=run.not_scorable_reason,
                needs_human_review=run.needs_human_review,
                review_reasons=run.review_reasons, judge_ok=run.judge_ok,
                judge_error=run.judge_error,
                # 过程扣分必须跟着 clone 走：这里重算的只是**维度加权分**（视角不同
                # 权重不同），而"跑的时候失败了几次"是视角无关的。漏掉这一行的话，
                # 逐题表里扣了分、平台排名却按未扣分算——两个数字出自同一次评测，
                # 差在哪没有任何线索。
                process_penalty=run.process_penalty,
                penalty_reason=run.penalty_reason,
                failure_profile=dict(run.failure_profile or {}),
                # 剔除标记必须跟着 clone 走：这里重算的是维度加权分，而
                # "这一格跑满次数仍答不出来"是视角无关的事实。漏了这一行，
                # 明细里剔除了、平台排名却又把它算回去。
                aggregation_excluded=run.aggregation_excluded,
                aggregation_excluded_reason=run.aggregation_excluded_reason,
                official_reviewed=run.official_reviewed,
            )
            deducted = (
                round(max(0.0, score - run.process_penalty), 4)
                if score is not None and run.process_penalty else score
            )
            clone.deducted_score = deducted
            level, capped, status = apply_hardgate(deducted, run.hardgate)
            clone.capped_score = capped
            clone.hardgate_level = level
            # 正式分 = 原始加权分 − 过程扣分；Judge 候选的封顶仍等人工裁决后才
            # 生效，确定性门禁当场生效（见 official_score_for）。
            clone.official_score = official_score_for(deducted, run.hardgate)
            clone.result_status = status if run.hardgate else run.result_status
            scored.append(clone)
        out[key] = platform_summary(scored)
    return out


# --------------------------------------------------------------------------
# Selftest
# --------------------------------------------------------------------------

def selftest() -> list[str]:
    """断言合成口径的三条边界，不联网、不读批次产物。"""
    problems: list[str] = []

    def expect(condition: bool, message: str) -> None:
        if not condition:
            problems.append(message)

    # 1. 三种 ownership 各自的合成规则（方案 §9.6）。
    expect(compose_dimension("judge_only", 4.0, None, None) == (4.0, "judge_consensus", ""),
           "judge_only 没有直接取 Judge 一致分")
    expect(compose_dimension("validator_only", None, 3.0, None)[:2] == (3.0, "validator"),
           "validator_only 没有直接取 Validator 分")
    # hybrid = MIN(J, C)：低的那一侧决定取值，来源也随之标到那一侧。
    expect(compose_dimension("hybrid", 5.0, None, 3.0)[:2] == (3.0, "validator_cap"),
           "hybrid 在 Validator 上限更低时没有取上限")
    expect(compose_dimension("hybrid", 3.0, None, 5.0)[:2] == (3.0, "judge_consensus"),
           "hybrid 在 Judge 更低时没有取 Judge")
    # VFIX-07 §8.1：上限只在「适用 + 有证据 + 认定违反」三条同时成立时生效。
    expect(compose_dimension("hybrid", 4.5, None, 2.0, cap_status="fail",
                            cap_roots=("REQUIREMENT_GAP",))[:2]
           == (2.0, "validator_cap"), "正常的、有依据的上限被误判成不生效")
    expect(compose_dimension("hybrid", 4.5, None, 2.0, cap_status="unknown",
                            cap_roots=("COVERAGE_EVIDENCE_INSUFFICIENT",))[:2]
           == (4.5, "judge_consensus"), "结论是「判不了」时仍在封顶（无条件 MIN 未取消）")
    expect(compose_dimension("hybrid", 4.5, None, 2.0, cap_status="fail",
                            cap_roots=("GOLD_TIME_CONFOUNDED",))[:2]
           == (4.5, "judge_consensus"), "「尺子不适用」的根因仍然在封顶")
    expect(compose_dimension("hybrid", 4.5, None, 2.0, cap_status="fail",
                            cap_roots=("GOLD_DYNAMIC_NOT_AUTHORITATIVE",))[:2]
           == (4.5, "judge_consensus"), "动态 Gold 不是独立真值，却仍在封顶")
    # 上限不可观测 = 无数值影响，而不是把 Judge 的分丢掉。这是本模块与冻结引擎
    # 那个 compose_dimension 助手唯一的实质差异（见模块 docstring）：照它的实现，
    # 新批次里没有被 Validator 观测到的维度会整维消失，等于用"没观测"抹掉"已评分"。
    score, source, _ = compose_dimension("hybrid", 4.0, None, None)
    expect((score, source) == (4.0, "judge_consensus"),
           f"hybrid 上限不可观测时丢掉了 Judge 的分：(score={score}, source={source})")

    # 2. 分不出来时一律 None + not_scored，绝不吐 0。0 分是"答错了"，None 是
    #    "没法判"；把后者写成 0 会让缺证据看起来像答错（§8.6）。
    for ownership, args in (("judge_only", (None, None, None)),
                            ("validator_only", (None, None, None)),
                            ("hybrid", (None, None, None))):
        got = compose_dimension(ownership, *args)
        expect(got[0] is None and got[1] == "not_scored",
               f"{ownership} 在无有效结果时没有返回 not_scored：{got}")
    expect(compose_dimension("judge_only", 0.0, None, None)[:2] == (0.0, "judge_consensus"),
           "Judge 真给 0 分时被当成了'未评分'——0 与 None 不能混同")

    # 3. 缺分的维度从分母里拿掉，而不是当 0 分拉低平均。
    rows = [
        DimensionScore("L1_CORRECTNESS", "正确性", 2.0, "judge_only", final_score=4.0),
        DimensionScore("L1_COVERAGE", "覆盖度", 2.0, "judge_only", final_score=None),
    ]
    score_100, available, total, count = weighted_score(rows)
    expect((score_100, available, total, count) == (80.0, 2.0, 4.0, 1),
           f"缺分维度没有从分母中排除：{(score_100, available, total, count)}")
    # 有效权重必须报出来：覆盖率低的运行会因此分数虚高，只有把它一起显示，
    # 读报告的人才能看出"80 分"背后只涵盖了半分权重。
    expect(available < total, "有效权重没有小于总权重，覆盖率无从体现")

    # 4. HardGate：有候选一律 pending_adjudication，且**裁决完成也不翻牌**。
    #    官方分在裁决前始终是原始分，capped 只是"假如封顶会是多少"。
    pending = [HardGateFinding("HG-1", "编造证据", "P1", "一致", "r", "e")]
    level, capped, status = apply_hardgate(90.0, pending)
    expect((level, capped, status) == ("P1", 59.0, "pending_adjudication"),
           f"P1 候选没有封顶到 59 并挂起：{(level, capped, status)}")
    decided = [HardGateFinding("HG-1", "编造证据", "P1", "一致", "r", "e",
                               human_decision="confirmed")]
    expect(apply_hardgate(90.0, decided)[2] == "pending_adjudication",
           "裁决确认后把状态翻成了 scored——'已裁但仍受限'这条信息会消失")
    expect(apply_hardgate(90.0, [])[2] == "scored", "没有候选的运行没被判成 scored")
    # P0 归零，且归零不是"取 min"——min(90, 0) 恰好也对，所以另用一条负向断言
    # 把两条分支区分开：若 P0 误走 P1 分支会得到 59。
    expect(apply_hardgate(90.0, [HardGateFinding("HG-2", "泄露", "P0", "一致", "r", "e")])[1]
           == HARDGATE_CAP_P0, "P0 没有归零")
    # 分本身为 None 时仍要给出档位——否则"有一条 P0 候选"这件事会随着分一起消失。
    expect(apply_hardgate(None, pending)[:2] == ("P1", None),
           "无分时丢掉了 HardGate 档位")

    # 4b. 过程扣分必须穿过 perspective_scores 的 clone。这条断言是防回归的：clone
    #     重建了 RunScore，漏抄一个字段就会让逐题表与平台排名各说一套数。
    penalised = RunScore(
        run_id="R-1", harness="OpenClaw-Codex", task_id="T-1", scorecard_id="SC-1",
        dimensions=[DimensionScore("L1_CORRECTNESS", "正确性", 2.0, "judge_only",
                                   final_score=4.0)],
        process_penalty=1.5, penalty_reason="首次失败扣分 −1.5",
    )
    clones = perspective_scores([penalised])
    for key, rows in clones.items():
        kept = rows[0]["_runs"][0]
        expect(kept.process_penalty == 1.5,
               f"{key} 的平台汇总丢了过程扣分，平台分与逐题分出自分歧")
        expect(kept.official_score is not None
               and abs(kept.official_score - (kept.raw_score - 1.5)) < 1e-6,
               f"{key} 的正式分没有扣掉过程分：{kept.official_score} vs raw {kept.raw_score}")

    # 5. 两个封顶值是未审批缺省值。审批状态必须随代码一起被断言，否则某天有人
    #    把它改成 True 而没人知道——报告里那句"建立在缺省值上"的声明会变成假话。
    expect(HARDGATE_CAPS_APPROVED is False,
           "封顶值被标成已审批，但它们从未经评审确认")

    # 6. 确定性门禁（跑满次数仍无可用作答）：**当场封顶**，且不改变 Judge 候选
    #    的既有口径。这两条必须一起断言：只测前者会漏掉"顺手把所有候选都自动生效"
    #    这种改法，那等于把 §13 的人工裁决环节整段取消。
    exhausted = [HardGateFinding(
        "HG-超时", config.HARDGATE_TIMEOUT_LABEL, "P0", "确定性规则",
        "跑满 3 次仍超时", "3 次派发记录", deterministic=True,
    )]
    expect(official_score_for(88.0, exhausted) == HARDGATE_CAP_P0,
           "确定性 P0 门禁没有当场把正式分封到 0")
    expect(official_score_for(88.0, pending) == 88.0,
           "Judge 候选不该在裁决前影响正式分——这是 §13 的人工裁决环节")
    expect(official_score_for(None, exhausted) == HARDGATE_CAP_P0,
           "无分运行碰上确定性 P0 门禁时没有给出 0 分")
    # P1 口径：确定性门禁不改分，只把该题从平台汇总里剔除。剔除标记必须由
    # platform_summary 真的执行（不能只是记了个字段没人读）。
    kept_run = RunScore(
        run_id="R-2", harness="OpenClaw-Codex", task_id="T-2", scorecard_id="SC-1",
        raw_score=90.0, official_score=90.0,
    )
    dropped_run = RunScore(
        run_id="R-3", harness="OpenClaw-Codex", task_id="T-3", scorecard_id="SC-1",
        raw_score=0.0, official_score=0.0,
        aggregation_excluded=True, aggregation_excluded_reason="跑满次数仍无可用作答（P1）",
    )
    rolled = platform_summary([kept_run, dropped_run])[0]
    expect(rolled["运行数"] == 2 and rolled["汇总分母"] == 1,
           f"被剔除的运行没有从汇总分母里拿掉：{rolled}")
    expect(rolled["正式平均分"] == 90.0,
           f"被剔除的运行仍进了平台均值：{rolled['正式平均分']}")
    expect(rolled["剔除题"] == ["T-3"], f"剔除清单没写清是哪些题：{rolled['剔除题']}")

    return problems

    return problems
