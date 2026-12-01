"""Layer 1C -- 评分一致性复核（方案 §11）。

**这一层发现异常，但不改分。** §11 开头就把定位写死了：它是"发现评分异常"的
机制，不是用排名改分的捷径。所以本模块的产物里没有"新分数"这个字段，只有
异常、复核结论和建议的业务处置。任何修分都要走 §11.2 末段的新 Score Bundle
版本，那不在本模块职责内。

## 为什么它必须在 Layer 1B 之后

§11.2 第 1 步是"封存两位 Judge 的首轮相对比较，确保未受原分锚定"。这句话同时
是对**执行顺序**的约束：Layer 1C 要读 Layer 1A 的绝对分，但它引用的相对关系必须
是**在没看过绝对分时**产生的。顺序颠倒——先读绝对分再比较——并不会报错，只会在
相对结论里混进锚定效应，而产物上看不出来。

所以本模块的第一件事就是校验 Layer 1B 产物里首轮确实是"干净"的
（:func:`_first_round_is_sealed`），不干净就整层 ``not_verifiable``。这是本模块
唯一一处可以拒绝出结论的地方，因为上层的信任是它存在的全部前提。

## 两类异常的区别

§11.1 的六种情形里,只有一半是"评分可能错了":

- 排序反向、分值拉开异常、事实冲突、量尺漂移 —— 指向具体问题，给出处置。
- 区分度不足、不可核验 —— 前者**明确不自动认错**（§11.1 首选处理原文：「不自动
  认错，抽检整数档是否容纳细微差异」），后者是版本不匹配导致根本没法比。

把后者也报成异常会让异常池充满噪声,人工复核的人会开始跳着看——那一跳就把真
问题也跳过去了。所以两类分开记，且在汇总里分别计数。

## 只核由 Judge 打出的维度

相对关系与绝对分不是无条件可比的。Layer 1B 的判词是"整体上哪份答案更好"，而
一个维度的绝对分可能**根本不由 Judge 产生**：``validator_only`` 维的分出自
Validator，被 ``validator_cap`` 压住的维的分出自守门（见 ``scoring.
compose_dimension``）。拿整体判词去核这些维度，是在比两样不同的东西，报出来的
结论必然指向错误的责任方。

这不是理论顾虑。本轮实测 9 条 ``order_reversed`` 里有 7 条属此类——两份答案的
``judge_consensus`` 完全相同，分差全部来自 Validator 或上限。把它们当成"评分
尺度异常"交给人工，人工会去找两位 Judge 对账，而两位 Judge 在这一维上说的
本来就是同一句话。

判据是 ``final_source == "judge_consensus"``，它恰好精确地表达"这个分是 Judge
的一致分、且没有上限压住它"（见 :meth:`AbsoluteRecord.judge_produced`）。被挡下
的维度不静默丢弃，而是进 ``coverage.judge_produced_gate``：否则"没报异常"和
"没核"在产物上长得一样，收紧判据就成了无法察觉的降噪。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from eval_suite.core import layers as L

#: 产物 schema。改动结构会让 ``validity`` 的读取口径与它对不上，须同步。
#:
#: 1.1.0：加了 ``coverage.judge_produced_gate``。升版是因为**同一份比较产物在
#: 1.0.0 与 1.1.0 下会得出不同的异常条数**——不升版的话，两个版本的产物混在
#: 一起时没人能解释为什么"同一批数据两次跑出来不一样"。
SCHEMA_VERSION = "harness-layer1c/1.1.0"

#: 产物文件名，与 ``comparison.REPORT_NAME`` 同目录（`05_evaluation`）。
REPORT_NAME = "layer1c_consistency.json"

#: 相对关系必须建立在这一套 Layer 1A 值之上。方案没有给阈值（见模块末段
#: 「待冻结阈值」），这里给的是**可执行但显式标注未审批**的缺省值。
#:
#: 阈值取 1.0 分（本批 0–5 档），依据来自本批实测：488 个维度分的实际取值是
#: {0, 0.5, 1.5, 2, 2.5, 3, 3.5, 4, 4.5, 5}——即实际最小可分辨间隔是 0.5。
#: 阈值取 1.0 相当于"两档"，是"明显"的最低合理读数。**这个数必须在正式批次前
#: 由评审确认**，理由见 §11.1 的"明显"是个未定义词。
DEFAULT_MATERIAL_GAP = 1.0
#: 绝对分接近到什么程度算"接近"（对应"相对差异明确但绝对分接近"）。
DEFAULT_CLOSE_GAP = 0.5
#: 两位复核人之间允许的最大差（超出即记审议未定）。同样是缺省值。
DEFAULT_REVIEWER_GAP = 1.0

#: 本层**不改分**。这个常量是给读产物的人看的，不是装饰：``correction_proposed``
#: 只是"建议"，落分要走 §11.2 末段的新 Score Bundle。
APPLIES_CORRECTION = False

#: 方案未给阈值时，产物里要显式声明这件事。写成字段而不是注释，是因为产物会被
#: 单独拿去做评审，注释到不了那里。
THRESHOLDS_APPROVED = False


class ConsistencyError(RuntimeError):
    """输入不足或版本不匹配，无法复核。"""


def _is_number(value: Any) -> bool:
    """``bool`` 是 ``int`` 的子类，不能让 True 混进来当"有分"。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# --------------------------------------------------------------------------
# 相对关系的读取（Layer 1B 产物）
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class RelativeClaim:
    """一条由 Layer 1B 确立的相对关系，已还原成 run_id。"""

    task_id: str
    comparison_id: str
    better: str          # run_id
    worse: str           # run_id
    alignment: str       # L.ALIGNMENT_STATUS
    #: 这条关系来自哪个比较轮次。首轮之外的关系带锚定，不能用于一致性检查。
    round_index: int

    @property
    def sealed(self) -> bool:
        return self.round_index == 1


@dataclass(frozen=True)
class ConfidenceClaim:
    """一条"两位 Judge 都认为并列"的组内关系（对应 §11.1 的分值拉开异常）。"""

    task_id: str
    comparison_id: str
    members: tuple[str, ...]
    alignment: str
    round_index: int

    @property
    def sealed(self) -> bool:
        return self.round_index == 1


def _first_round_is_sealed(payload: Mapping[str, Any]) -> tuple[bool, str]:
    """首轮是否确实未被锚定物污染（§11.2 第 1 步）。

    只看 ``B-CP-001`` 判定的那五个字段，不新造判据：两处各写一套,迟早一处被改
    而另一处没有,而"哪一处漏了"在产物上看不出来。
    """
    from eval_suite.layer1.comparison import _LEAK_KEYS

    for group in payload.get("groups") or []:
        rounds = group.get("rounds") or []
        if not rounds:
            return False, f"{group.get('comparison_id') or group.get('task_id')} 无比较轮次"
        first = rounds[0]
        leaked = [k for k in _LEAK_KEYS if first.get(k)]
        if leaked:
            return False, (f"{group.get('comparison_id') or group.get('task_id')} "
                           f"首轮带了锚定物：{'、'.join(leaked)}")
    return True, ""


def relative_claims(payload: Mapping[str, Any],
                    *, first_round_only: bool = True) -> list[RelativeClaim]:
    """把 Layer 1B 产物里确立的相对关系拉平成一组 claim（已换回 run_id）。

    只取 ``established_relations``：``unresolved_relations`` 是"判不了",拿它去做
    一致性检查等于拿"不知道"去质问绝对分。并列（``ranking_groups``）也不是先后
    关系，另由 :func:`confidence_claims` 处理。
    """
    out: list[RelativeClaim] = []
    for group in payload.get("groups") or []:
        task_id = str(group.get("task_id") or "")
        cid = str(group.get("comparison_id") or task_id)
        alignment = str(group.get("alignment_status") or "unresolved")
        for index, rnd in enumerate(group.get("rounds") or [], start=1):
            round_index = int(rnd.get("round") or index)
            if first_round_only and round_index != 1:
                continue
            labels = rnd.get("candidate_labels") or {}
            run_ids = [str(x) for x in (rnd.get("candidates") or [])]
            for rel in (rnd.get("overall") or {}).get("established_relations") or []:
                if not isinstance(rel, Mapping):
                    continue
                better = _to_run_id(rel.get("better"), labels, run_ids)
                worse = _to_run_id(rel.get("worse"), labels, run_ids)
                if not better or not worse:
                    # 还原不出来就丢掉而不是照抄标号：产物里出现 C01 这种标号，
                    # 事后没人知道它指哪一份运行。
                    continue
                out.append(RelativeClaim(
                    task_id=task_id, comparison_id=cid, better=better, worse=worse,
                    alignment=alignment, round_index=round_index,
                ))
    return out


def confidence_claims(payload: Mapping[str, Any],
                      *, first_round_only: bool = True) -> list[ConfidenceClaim]:
    """首轮里评委明确判为并列的组内关系。

    读 ``strong_consensus`` 与 ``single_judge`` 的 ``ranking_groups``：其余各档下
    ``comparison._merge_two`` 已经把并列组清空了（**未决不是并列**），所以这里
    看到的分组才是评委真正判为分不出高下的。单评委时是该评委的并列结论，
    没有交叉核验，但仍是可用于对账的相对判词。
    """
    out: list[ConfidenceClaim] = []
    for group in payload.get("groups") or []:
        if str(group.get("alignment_status") or "") not in ("strong_consensus", "single_judge"):
            continue
        task_id = str(group.get("task_id") or "")
        cid = str(group.get("comparison_id") or task_id)
        for index, rnd in enumerate(group.get("rounds") or [], start=1):
            round_index = int(rnd.get("round") or index)
            if first_round_only and round_index != 1:
                continue
            labels = rnd.get("candidate_labels") or {}
            run_ids = [str(x) for x in (rnd.get("candidates") or [])]
            merged = rnd.get("overall") or {}
            for block in merged.get("ranking_groups") or []:
                if not isinstance(block, (list, tuple)):
                    continue
                members = tuple(
                    rid for rid in (_to_run_id(x, labels, run_ids) for x in block) if rid
                )
                if len(members) > 1:
                    out.append(ConfidenceClaim(
                        task_id=task_id, comparison_id=cid, members=members,
                        alignment=str(group.get("alignment_status") or "strong_consensus"),
                        round_index=round_index,
                    ))
    return out


def _to_run_id(value: Any, labels: Mapping[str, str],
               run_ids: Sequence[str]) -> str:
    """``C01`` -> run_id；本来就是 run_id 的原样返回。

    两种都接受是有原因的：``candidates`` 是 run_id 而 ``candidate_labels`` 是
    标号映射，Layer 1B 换过口径，产物里两种都出现过。这里都认，比赌一种更省事，
    也比"认不出来就丢"更安全——丢了会让一致性检查**少查**一对，而少查不报错。
    """
    text = str(value or "")
    if not text:
        return ""
    mapped = labels.get(text)
    if mapped:
        return str(mapped)
    return text if text in set(map(str, run_ids)) else ""


# --------------------------------------------------------------------------
# Layer 1A 的读取（封存之后才允许）
# --------------------------------------------------------------------------

@dataclass
class AbsoluteRecord:
    """一次运行在该题上的绝对评分读数（§11.2 第 2 步的输入）。"""

    run_id: str
    harness: str = ""
    task_id: str = ""
    #: 维度 -> 普通分（未封顶）。方案 §11.1 说的是"绝对分"，取 ``final_score``
    #: 之外还留 ``ordinary``：HardGate 封顶后的分不能拿来比尺度,那是守门的结果
    #: 而不是评分的尺度。
    dimensions: dict[str, float] = field(default_factory=dict)
    #: 维度 -> 是否被 HardGate 封顶过。封顶维度不参与尺度异常判定。
    gated: dict[str, bool] = field(default_factory=dict)
    #: 维度 -> 评分时的理由（用于人工复核时对照，不参与自动判据）。
    reasons: dict[str, str] = field(default_factory=dict)
    #: 维度 -> 评分来源口径（``ownership``：judge_only / hybrid / validator_only）。
    #: 所有权说的是"谁有权改这一维"。它**不能**用来判"这个分是不是 Judge 打的"
    #: ——hybrid 维完全可能被判词与上限合成改写。真要判产出方请用 :attr:`composed`。
    sources: dict[str, str] = field(default_factory=dict)
    #: 维度 -> 合成来源（``final_source``）。取 ``judge_consensus`` 表示这个分就是
    #: Judge 的一致分、且没有任何上限压住它，即"这个数是 Judge 打的"。
    composed: dict[str, str] = field(default_factory=dict)
    review_marks: list[str] = field(default_factory=list)

    def score(self, dimension: str) -> float | None:
        return self.dimensions.get(dimension)

    def comparable(self, dimension: str) -> bool:
        """这个维度能不能拿来比尺度。

        封顶分和被标了强制复核的分不能：前者是守门结果，后者已经进过复核池。
        """
        if self.gated.get(dimension):
            return False
        value = self.dimensions.get(dimension)
        return _is_number(value)

    def judge_produced(self, dimension: str) -> bool:
        """这一维的绝对分**是不是 Judge 打的**。

        Layer 1B 的判词是"整体上哪份答案更好"。拿它去核一个**不由 Judge 产生**的
        维度，是在比两样不同的东西，必然产出误报。实测三种情形：

        * ``validator_only``（如 LEG-033 的 L2_EFFICIENCY）：两份答案的
          ``judge_consensus`` 都是 3.0，分是 Validator 的 0 与 5。判词对"这一维该
          几分"没有信息量。判成"排序反向"是指向 Validator 的误报。
        * ``hybrid`` 且被上限压住（如 NEW-003 的 L1_EVIDENCE）：两份的
          ``judge_consensus`` 都是 5.0，分差是 ``validator_cap=0`` 压出来的。
          同理。
        * ``judge_only``（如 PRE-002 的 L1_RESEARCH）：1.5 与 2.5 都是
          ``judge_consensus``，两位 Judge 说 DSH 更优却给了它更低的分。**这才是
          §11.1 第 1 行的真信号。**

        判据取 ``final_source == "judge_consensus"``：它精确地同时排除了上面两种
        情形——validator_only 的 source 是 ``validator``，被上限压住的是
        ``validator_cap``，只有"Judge 分原样生效"才落在 ``judge_consensus``。
        （见 ``scoring.compose_dimension``。）
        """
        return self.composed.get(dimension) == "judge_consensus"


def _dimension_blob(record: Mapping[str, Any], view: str) -> Mapping[str, Any] | None:
    """取某一视角（P1/P2）的维度块。P1 是主视角（§8.6）。

    P1 缺席时返回 ``None`` 而不是回退 P2：两个视角的口径不同（P2 排除效率维度
    并改用统一覆盖归一），混用会让"到底在比哪个口径"变得不可回答。
    """
    scores = record.get("scores") or {}
    block = scores.get(view)
    return block if isinstance(block, Mapping) else None


def absolute_records(records: Sequence[Mapping[str, Any]],
                     *, view: str = "P1") -> dict[str, AbsoluteRecord]:
    """把 ``eval_results.json`` 的 records 读成 ``run_id -> AbsoluteRecord``。"""
    out: dict[str, AbsoluteRecord] = {}
    for record in records:
        block = _dimension_blob(record, view)
        if block is None:
            continue
        run_id = str(record.get("run_id") or block.get("run_id") or "")
        if not run_id:
            continue
        item = AbsoluteRecord(
            run_id=run_id,
            harness=str(record.get("harness") or block.get("harness") or ""),
            task_id=str(record.get("task_id") or block.get("task_id") or ""),
        )
        for dim in block.get("dimensions") or []:
            name = str(dim.get("dimension") or "")
            if not name:
                continue
            value = dim.get("final_score")
            if _is_number(value):
                item.dimensions[name] = float(value)
            item.gated[name] = str(dim.get("final_source") or "") == "hardgate_capped"
            reason = str(dim.get("note") or "") or str(dim.get("review_reason") or "")
            if reason:
                item.reasons[name] = reason[:600]
            item.sources[name] = str(dim.get("ownership") or "")
            item.composed[name] = str(dim.get("final_source") or "")
            if dim.get("mandatory_review") or dim.get("review_reason"):
                item.review_marks.append(name)
        out[run_id] = item
    return out


# --------------------------------------------------------------------------
# 六种异常（§11.1）
# --------------------------------------------------------------------------

def _anomaly(code: str, *, task_id: str, comparison_id: str, dimension: str,
             candidates: Sequence[str], detail: str, first_action: str,
             evidence: Mapping[str, Any] | None = None) -> dict[str, Any]:
    if code not in L.CONSISTENCY_ANOMALY:
        raise ConsistencyError(f"未登记的一致性异常：{code}")
    return {
        "anomaly": code,
        "task_id": task_id,
        "comparison_id": comparison_id,
        "dimension": dimension,
        "candidates": list(candidates),
        "detail": detail,
        # §11.1 的「首选处理」逐条落进产物：复核的人需要知道方案期望他先看什么，
        # 而不是只看到一个异常名。
        "first_action": first_action,
        "evidence": dict(evidence or {}),
    }


#: §11.1 六行的「首选处理」原文。写在这里而不是散在判据里，是为了让产物能自解释。
FIRST_ACTIONS = {
    "order_reversed": "检查 Rubric 尺度、遗漏证据和评分范围",
    "score_spread": "审核原分理由与上限合成",
    "low_discrimination": "不自动认错，抽检整数档是否容纳细微差异",
    "fact_conflict": "转 Gold 或 Validator 复核，不让 Judge 凭观感推翻事实",
    "scale_drift": "审核 Rubric 锚点和两 Judge 使用尺度",
    "not_verifiable": "标记 not_verifiable，修复版本后再审",
}

#: 六种情形里哪些属于"明确指向问题"，哪些属于"观察项/无法判定"。
#: 分开是为了让人工复核池不被观察项灌满——见模块头部说明。
ACTIONABLE_ANOMALIES = frozenset({
    "order_reversed", "score_spread", "fact_conflict", "scale_drift",
})


def detect_anomalies(
    claims: Sequence[RelativeClaim],
    confidences: Sequence[ConfidenceClaim],
    absolutes: Mapping[str, AbsoluteRecord],
    *,
    material_gap: float = DEFAULT_MATERIAL_GAP,
    close_gap: float = DEFAULT_CLOSE_GAP,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """逐维比对相对关系与绝对分，产出 ``(异常, 被跳过而未核的维度)``。

    只用 Layer 1B **首轮**的关系（``claim.sealed`` 为假的一律跳过）：带锚定物的
    轮次拿来做一致性检查，是把被污染的东西当基准。

    每个"维度"都单独判：整份答案的总分高低会掩盖单维度的反向——两份交付总分
    接近,完全可能一个正确性高而另一个交付物漂亮,那种反向是正常的取舍，不是异常。

    只核**由 Judge 打出**的维度（:meth:`AbsoluteRecord.judge_produced`）。L1B 的
    判词是整体的，拿它去核 Validator 独占维或被上限压住的维，报出来的必然是指向
    错误责任方的误报——实测本轮 9 条 order_reversed 有 7 条属此类。

    第二个返回值是**被这道闸门挡下的维度**，不是内部细节：它让"少报了异常"和
    "本来就没异常"在产物上可分辨。没有它，收紧判据就成了一种无法察觉的降噪——
    报告只会变得更干净，而没人能说出干净是因为更准还是因为看得更少。
    """
    out: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for claim in claims:
        if not claim.sealed:
            continue
        better = absolutes.get(claim.better)
        worse = absolutes.get(claim.worse)
        if better is None or worse is None:
            out.append(_anomaly(
                "not_verifiable", task_id=claim.task_id,
                comparison_id=claim.comparison_id, dimension="",
                candidates=[claim.better, claim.worse],
                detail="相对关系指向的运行在绝对分产物里找不到，无法比对",
                first_action=FIRST_ACTIONS["not_verifiable"],
                evidence={"missing": [r for r in (claim.better, claim.worse)
                                      if r not in absolutes]},
            ))
            continue
        shared = sorted(set(better.dimensions) & set(worse.dimensions))
        for dimension in shared:
            if not (better.comparable(dimension) and worse.comparable(dimension)):
                # 封顶维、或分不是数（UNKNOWN/N/A）的维。同样留痕：这一条闸门原本
                # 就在，但它一直静默——收紧判据时最容易发生的事，就是"没报异常"被
                # 读成"没异常"。
                skipped.append({
                    "dimension": dimension,
                    "comparison_id": claim.comparison_id,
                    "task_id": claim.task_id,
                    "reason": "该维被 HardGate 封顶或取值不可比（封顶是守门结果，不是评分尺度）",
                    "better_source": better.composed.get(dimension, ""),
                    "worse_source": worse.composed.get(dimension, ""),
                    "better_ownership": better.sources.get(dimension, ""),
                    "worse_ownership": worse.sources.get(dimension, ""),
                })
                continue
            if not (better.judge_produced(dimension) and worse.judge_produced(dimension)):
                # 至少一侧的分不是 Judge 打的。判记录成 skipped 而不是丢弃：不然
                # "没检查"和"检查通过"在产物上长得一样（同 fact_conflict 的记法）。
                skipped.append({
                    "dimension": dimension,
                    "comparison_id": claim.comparison_id,
                    "task_id": claim.task_id,
                    "reason": "该维绝对分不由 Judge 产生，L1B 的整体判词对它没有信息量",
                    "better_source": better.composed.get(dimension, ""),
                    "worse_source": worse.composed.get(dimension, ""),
                    "better_ownership": better.sources.get(dimension, ""),
                    "worse_ownership": worse.sources.get(dimension, ""),
                })
                continue
            high = better.score(dimension) or 0.0
            low = worse.score(dimension) or 0.0
            gap = high - low
            if gap <= -material_gap:
                # 相对明确更优，同范围绝对分明显更低（§11.1 第 1 行）。
                out.append(_anomaly(
                    "order_reversed", task_id=claim.task_id,
                    comparison_id=claim.comparison_id, dimension=dimension,
                    candidates=[claim.better, claim.worse],
                    detail=(f"两位 Judge 一致判定 {claim.better} 更优，"
                            f"但该维绝对分 {high:g} 比 {claim.worse} 的 {low:g} "
                            f"低 {abs(gap):g} 分（阈值 {material_gap:g}）"),
                    first_action=FIRST_ACTIONS["order_reversed"],
                    evidence={"better_score": high, "worse_score": low,
                              "alignment": claim.alignment,
                              "better_source": better.composed.get(dimension, ""),
                              "worse_source": worse.composed.get(dimension, ""),
                              "better_ownership": better.sources.get(dimension, ""),
                              "worse_ownership": worse.sources.get(dimension, "")},
                ))
            elif gap >= material_gap:
                # 相对差异明确，但绝对分差……这里 gap 大，是"尺度拉开了"。
                # 真正的"区分度不足"是相对差异明确而分却接近，见下。
                continue
            elif gap < material_gap and abs(gap) < close_gap:
                # 相对差异明确（有先后关系），但绝对分接近或相同（§11.1 第 3 行）。
                out.append(_anomaly(
                    "low_discrimination", task_id=claim.task_id,
                    comparison_id=claim.comparison_id, dimension=dimension,
                    candidates=[claim.better, claim.worse],
                    detail=(f"{claim.better} 被判定更优，但该维绝对分仅相差 "
                            f"{abs(gap):g} 分（< {close_gap:g}），"
                            f"整数档可能容纳不了这一差异"),
                    first_action=FIRST_ACTIONS["low_discrimination"],
                    evidence={"better_score": high, "worse_score": low,
                              "alignment": claim.alignment,
                              "better_source": better.composed.get(dimension, ""),
                              "worse_source": worse.composed.get(dimension, "")},
                ))

    for claim in confidences:
        if not claim.sealed or len(claim.members) < 2:
            continue
        rows = [absolutes.get(member) for member in claim.members]
        if any(row is None for row in rows):
            continue
        present = [row for row in rows if row is not None]
        shared = sorted(set.intersection(*(set(r.dimensions) for r in present)))
        for dimension in shared:
            if not all(r.comparable(dimension) for r in present):
                skipped.append({
                    "dimension": dimension,
                    "comparison_id": claim.comparison_id,
                    "task_id": claim.task_id,
                    "reason": "该维被 HardGate 封顶或取值不可比（封顶是守门结果，不是评分尺度）",
                    "better_source": "",
                    "worse_source": "",
                    "better_ownership": "",
                    "worse_ownership": "",
                })
                continue
            if not all(r.judge_produced(dimension) for r in present):
                skipped.append({
                    "dimension": dimension,
                    "comparison_id": claim.comparison_id,
                    "task_id": claim.task_id,
                    "reason": "该维绝对分不由 Judge 产生，判词并列对它没有信息量",
                    "better_source": "",
                    "worse_source": "",
                    "better_ownership": "",
                    "worse_ownership": "",
                })
                continue
            values = [r.score(dimension) or 0.0 for r in present]
            spread = max(values) - min(values)
            if spread >= material_gap:
                # 相对并列，但绝对分差明显（§11.1 第 2 行）。
                out.append(_anomaly(
                    "score_spread", task_id=claim.task_id,
                    comparison_id=claim.comparison_id, dimension=dimension,
                    candidates=list(claim.members),
                    detail=(f"两位 Judge 一致认为 {'、'.join(claim.members)} 并列，"
                            f"但该维绝对分跨度达 {spread:g} 分（阈值 {material_gap:g}）"),
                    first_action=FIRST_ACTIONS["score_spread"],
                    evidence={"scores": dict(zip(claim.members, values)),
                              "alignment": claim.alignment},
                ))
    return out, skipped


def detect_fact_conflicts(
    claims: Sequence[RelativeClaim],
    absolutes: Mapping[str, AbsoluteRecord],
) -> list[dict[str, Any]]:
    """相对理由与已确认事实冲突的**检出位**（§11.1 第 4 行）。

    这一项**本轮无法自动执行**，而且不能假装执行了。自动判"Judge 的相对判断与
    confirmed Gold 冲突"需要把相对理由里的每一句事实主张拿去和 Gold 逐条对账——
    那是 Validator 的职责，不是文本相似度能替代的。用 LLM 再判一次只是把同一个
    Judge 的判断换个地方再来一遍，反而制造"已交叉核对"的假象。

    所以这里返回空列表，并在产物里把这一条记成 ``NOT_RUN``（见
    :func:`evaluate_batch` 的 ``coverage``）。§11.1 给它的处置是"转 Gold 或
    Validator 复核，不让 Judge 凭观感推翻事实"——这件事本来就要人工或 Validator
    做，记成"自动通过"会把未执行说成合格。

    留这个函数而不是删掉，是为了让"这一条没做"在代码里有一个位置：删掉之后，
    读代码的人只会看到 §11.1 的六行里少了一行，而不会知道少的那行是有意的。
    """
    del claims, absolutes  # 见 docstring：本项不自动执行
    return []


def detect_scale_drift(
    claims: Sequence[RelativeClaim],
    absolutes: Mapping[str, AbsoluteRecord],
) -> list[dict[str, Any]]:
    """量尺漂移（§11.1 第 5 行）：某一维的原分在整批范围内共同偏高或偏低。

    判据刻意简单且**可解释**：一维的分数全部挤在 0–5 档的两端之外，或者该维在
    本批里根本没有区分度（所有候选同分）。复杂判据会让"为什么报了这个"无法回答，
    而人工复核的人第一个问题就是它。

    不做"跨批次比均值"：批次之间题面、Gold、合同都可能不同，比均值等于拿两把
    不同的尺子互相校准。§11.1 要审的是"该 Judge 的尺度",不是"这批分比上批高"。

    **这一项不设 judge_produced 闸门**，与 :func:`detect_anomalies` 不同：那里比的
    是"相对关系 vs 绝对分"，核到非 Judge 产的维度上是在比两样不同的东西；这里看
    的是一维在本批内的分布，那个分布客观存在，谁产的都成立。但 §11.1 给这一行的
    首选处理是"审核 Rubric 锚点和**两位 Judge** 使用尺度"，指向的是产出方——所以
    异常里带上 ``producers``，把该找谁复核写清楚，而不是让读报告的人拿着一条指向
    Judge 的处置去找一个由 Validator 定的维。
    """
    out: list[dict[str, Any]] = []
    by_dimension: dict[str, list[tuple[str, float]]] = {}
    producers: dict[str, set[str]] = {}
    for record in absolutes.values():
        for dimension, value in record.dimensions.items():
            if record.comparable(dimension):
                by_dimension.setdefault(dimension, []).append((record.run_id, value))
                producers.setdefault(dimension, set()).add(
                    record.composed.get(dimension, "") or "unknown")

    seen_tasks = {c.task_id for c in claims if c.sealed}
    for dimension, pairs in sorted(by_dimension.items()):
        values = [value for _, value in pairs]
        if len(values) < 4:
            # 样本太少时"全都偏高"和"题正好都简单"无法区分。
            continue
        if max(values) - min(values) < DEFAULT_CLOSE_GAP:
            out.append(_anomaly(
                "scale_drift", task_id="", comparison_id="",
                dimension=dimension,
                candidates=[run_id for run_id, _ in pairs][:12],
                detail=(f"{dimension} 在本批 {len(values)} 次评分里跨度不足 "
                        f"{DEFAULT_CLOSE_GAP:g} 分（{min(values):g}–{max(values):g}），"
                        f"该维不具备区分度"),
                first_action=FIRST_ACTIONS["scale_drift"],
                evidence={"min": min(values), "max": max(values),
                          "n": len(values), "tasks_in_scope": len(seen_tasks),
                          "producers": sorted(producers.get(dimension, set()))},
            ))
    return out


# --------------------------------------------------------------------------
# 复核结论（§11.2 步骤 3–4）
# --------------------------------------------------------------------------

#: 异常 -> 复核结论 -> 最终业务结论（§11.2 末段的六个值）。
#: 这张表是本模块的核心口径，写在模块级而不是散在分支里，是为了让"什么异常对应
#: 什么业务结论"变成一张可以逐行审的东西。
BIZ_BY_ANOMALY = {
    # 排序反向：先怀疑 Rubric 尺度与证据遗漏，不是先怀疑平台。
    "order_reversed": ("correction_proposed", "ABSOLUTE_SCORE_REVIEW"),
    # 并列却分差明显：问题在合成与上限，不在评语。
    "score_spread": ("review_required", "RELATIVE_COMPARISON_REVIEW"),
    # 区分度不足：明确不认错，抽检档位。业务上仍是绝对分要再审。
    "low_discrimination": ("review_required", "ABSOLUTE_SCORE_REVIEW"),
    # 事实冲突：不得让 Judge 凭观感推翻事实，转 Gold/Validator。
    "fact_conflict": ("review_required", "GOLD_OR_VALIDATOR_REVIEW"),
    # 量尺漂移：锚点与两 Judge 尺度问题，属于合同面的复核。
    "scale_drift": ("review_required", "CONTRACT_REVIEW"),
    # 不可核验：修版本后重审，本轮不给业务结论。
    "not_verifiable": ("not_verifiable", "INSUFFICIENT_EVIDENCE"),
}


@dataclass
class DimensionVerdict:
    """一个（比较组 × 维度）上的复核结论。"""

    comparison_id: str
    task_id: str
    dimension: str
    outcome: str
    business: str
    anomalies: list[str] = field(default_factory=list)
    detail: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "comparison_id": self.comparison_id,
            "task_id": self.task_id,
            "dimension": self.dimension,
            "outcome": self.outcome,
            "business": self.business,
            "anomalies": list(self.anomalies),
            "detail": self.detail,
        }


def _outcome_for(anomalies: Sequence[Mapping[str, Any]]) -> tuple[str, str]:
    """多条异常落在同一维度上时的合并口径。

    **不可核验优先**：一条关系根本没法核验时，同维度其他的"发现了问题"都不成立
    ——你不知道那些结论建立在什么之上。其余情况下取"最先要处理的"：
    ``correction_proposed`` 比 ``review_required`` 更靠前（已经指向具体动作）。
    """
    codes = [str(a.get("anomaly") or "") for a in anomalies]
    if "not_verifiable" in codes:
        return "not_verifiable", "INSUFFICIENT_EVIDENCE"
    ranked: list[tuple[str, str]] = []
    for code in codes:
        pair = BIZ_BY_ANOMALY.get(code)
        if pair:
            ranked.append(pair)
    if not ranked:
        return "reasonable", "ABSOLUTE_SCORE_REASONABLE"
    if any(outcome == "correction_proposed" for outcome, _ in ranked):
        chosen = next(p for p in ranked if p[0] == "correction_proposed")
    else:
        chosen = ranked[0]
    return chosen


def evaluate_verdicts(
    anomalies: Sequence[Mapping[str, Any]],
) -> list[DimensionVerdict]:
    """把异常按（比较组 × 维度）聚成复核结论。

    没有异常的组合也**不产出** ``reasonable`` 条目：那份产物会很短，但每一行都
    是"看过并有依据的"。给没异常的组合也填一行，会让"合理"这个词从结论退化成
    默认值，人工复核的人也就不会再读它了。

    不过量尺漂移例外——它挂在维度上而不是比较组上，没有 comparison_id，所以
    总是单独成行。这是它的性质决定的：它说的是整批的尺度，不是某次比较。
    """
    buckets: dict[tuple[str, str, str], list[Mapping[str, Any]]] = {}
    for item in anomalies:
        key = (str(item.get("comparison_id") or ""),
               str(item.get("task_id") or ""),
               str(item.get("dimension") or ""))
        buckets.setdefault(key, []).append(item)

    out: list[DimensionVerdict] = []
    for (cid, task_id, dimension), items in sorted(buckets.items()):
        outcome, business = _outcome_for(items)
        codes = sorted({str(i.get("anomaly") or "") for i in items})
        out.append(DimensionVerdict(
            comparison_id=cid, task_id=task_id, dimension=dimension,
            outcome=outcome, business=business, anomalies=codes,
            detail="；".join(str(i.get("detail") or "") for i in items)[:1200],
        ))
    return out


# --------------------------------------------------------------------------
# 批次汇总
# --------------------------------------------------------------------------

def _coverage(claims: Sequence[RelativeClaim],
              confidences: Sequence[ConfidenceClaim],
              sealed: bool,
              skipped: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
    """本层实际执行了哪些检查、哪些没执行、哪些被跳过。

    分三类记，缺任何一类，"没检查"和"检查通过"在产物上就长得一样：

    * ``NOT_RUN`` —— 这一项本轮不具备执行条件（首轮未封存、或本层职责之外）。
    * ``skipped_by_gate`` —— 有可比对象、但被判据挡下的维度。收紧判据最危险的
      副作用就是**静默降噪**：报告变干净了，而分不清是变准了还是看得更少了。
    * ``SKIPPED`` 计数 —— 上面那批的条数。

    §11.1 有六行，其中"事实冲突"本轮无法自动执行（见
    :func:`detect_fact_conflicts`），记 ``NOT_RUN`` 而不是省略。
    """
    gate_skipped = [dict(row) for row in skipped]
    by_reason: dict[str, int] = {}
    for row in gate_skipped:
        key = str(row.get("reason") or "")
        by_reason[key] = by_reason.get(key, 0) + 1
    return {
        "relative_claims": len(claims),
        "confidence_claims": len(confidences),
        "checks": {
            "order_reversed": "RUN" if sealed else "NOT_RUN",
            "score_spread": "RUN" if sealed else "NOT_RUN",
            "low_discrimination": "RUN" if sealed else "NOT_RUN",
            # 需要 Validator/Gold 逐条对账，不属于本层职责（§11.1 首选处理即为转出）。
            "fact_conflict": "NOT_RUN",
            "scale_drift": "RUN",
            "not_verifiable": "RUN",
            # 不是一项检查，而是一道闸门：只在 Judge 产出的维度上核相对关系。
            # 它自己不会报异常，所以必须在这里说明它拦掉了多少。
            "judge_produced_gate": "SKIPPED" if gate_skipped else "RUN",
        },
        "not_run_reason": {
            "fact_conflict": ("要求把相对理由里的每条事实主张与 confirmed Gold 逐条"
                              "对账，属 Validator 职责；由本层用语言模型复判只是换处"
                              "重做同一个 Judge 的判断，会制造已交叉核对的假象。"
                              "§11.1 的处置本就是转 Gold/Validator 复核。"),
        },
        "judge_produced_gate": {
            "skipped": len(gate_skipped),
            "by_reason": by_reason,
            "items": gate_skipped,
            "note": ("L1B 判词是整体判断，只对由 Judge 打出的维度有信息量。"
                     "validator_only 维的分出自 Validator、被 validator_cap 压住的"
                     "维的分出自守门，拿整体判词去核它们会批量产出指向错误责任方的"
                     "误报。此处列出的维度**未被核对**，不等于核对通过。"),
        },
    }


def evaluate_batch(
    comparison: Mapping[str, Any] | None,
    records: Sequence[Mapping[str, Any]],
    *,
    view: str = "P1",
    material_gap: float = DEFAULT_MATERIAL_GAP,
    close_gap: float = DEFAULT_CLOSE_GAP,
) -> dict[str, Any]:
    """跑完整层，产出产物 payload。

    ``comparison`` 为 ``None``（Layer 1B 未执行）时**不抛错**：那一层的缺席是一
    种已知状态，此时本层整层 ``not_verifiable``。抛错会让链路断在这里，而正确的
    记法是"没得核"——与 Layer 3B 的 HOLD 口径一致。

    ``records`` 只在相对关系已封存后才会被真正读取；未封存时提前返回，不读绝对分。
    这个顺序在代码里是可见的，"先读后比"的回归改不动它。
    """
    sealed, seal_reason = (True, "") if comparison is None else _first_round_is_sealed(
        comparison or {})
    if comparison is None:
        sealed, seal_reason = False, "本轮没有 Layer 1B 比较产物"

    if not sealed:
        return {
            "schema_version": SCHEMA_VERSION,
            "view": view,
            "layer1b_sealed": False,
            "seal_reason": seal_reason,
            "thresholds": _thresholds(material_gap, close_gap),
            "applies_correction": APPLIES_CORRECTION,
            "verdicts": [],
            "anomalies": [],
            "coverage": _coverage([], [], sealed=False),
            "summary": {
                "verdict_counts": {"not_verifiable": 0},
                "anomaly_counts": {"not_verifiable": 0},
                "business_counts": {"INSUFFICIENT_EVIDENCE": 0},
                "actionable": 0,
                "observations": 0,
            },
            "notes": ["首轮未封存，本层不读取绝对分、不产出复核结论"],
        }

    claims = relative_claims(comparison or {})
    confidences = confidence_claims(comparison or {})
    absolutes = absolute_records(records, view=view)

    anomalies, gate_skipped = detect_anomalies(
        claims, confidences, absolutes,
        material_gap=material_gap, close_gap=close_gap)
    anomalies += detect_fact_conflicts(claims, absolutes)
    anomalies += detect_scale_drift(claims, absolutes)

    verdicts = evaluate_verdicts(anomalies)

    counts: dict[str, int] = {}
    for verdict in verdicts:
        counts[verdict.outcome] = counts.get(verdict.outcome, 0) + 1
    biz: dict[str, int] = {}
    for verdict in verdicts:
        biz[verdict.business] = biz.get(verdict.business, 0) + 1
    anomaly_counts: dict[str, int] = {}
    for item in anomalies:
        code = str(item.get("anomaly") or "")
        anomaly_counts[code] = anomaly_counts.get(code, 0) + 1

    return {
        "schema_version": SCHEMA_VERSION,
        "view": view,
        "layer1b_sealed": True,
        "seal_reason": "",
        "thresholds": _thresholds(material_gap, close_gap),
        # §11 定位：发现异常，不改分。这个字段被读的人误会一次，整层的产出就会被
        # 当成"已修订的分"。
        "applies_correction": APPLIES_CORRECTION,
        "verdicts": [v.to_json() for v in verdicts],
        "anomalies": list(anomalies),
        "coverage": _coverage(claims, confidences, sealed=True,
                              skipped=gate_skipped),
        "summary": {
            "relative_claims": len(claims),
            "confidence_claims": len(confidences),
            "runs_with_absolute": len(absolutes),
            "verdict_counts": counts,
            "anomaly_counts": anomaly_counts,
            "business_counts": biz,
            # 分开数：前者指向具体问题，后者是观察项/无法判定。混在一起计数会让
            # "本批 14 个异常"读起来很吓人而实际只有 3 个要动。
            "actionable": sum(v for k, v in anomaly_counts.items()
                              if k in ACTIONABLE_ANOMALIES),
            "observations": sum(v for k, v in anomaly_counts.items()
                                if k not in ACTIONABLE_ANOMALIES),
        },
        "notes": [
            "本层只发现异常，不修改任何分数（§11）",
            "任何修分须生成新的 Score Bundle 版本并保留原分与修订原因（§11.2）",
        ],
    }


def _thresholds(material_gap: float, close_gap: float) -> dict[str, Any]:
    """阈值必须随产物一起走，且要带上"是否已审批"。

    方案正文没有给这几个数（§11.1 用的是"明显"这个未定义词），所以缺省值只是
    让本层可执行，不是已批准的口径。产物里显式声明这件事，是为了让读报告的人
    知道那些"超过阈值"的结论建立在哪个数上。
    """
    return {
        "material_gap": material_gap,
        "close_gap": close_gap,
        "approved": THRESHOLDS_APPROVED,
        "note": ("方案 §11.1 未给定量化阈值（原文用「明显」），此处为可执行的缺省值；"
                 "必须在正式批次前由评审确认并冻结"),
    }


def write_report(payload: Mapping[str, Any], out_dir: Path | str,
                 *, prefix: str = "") -> list[Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    name = f"{prefix}_{REPORT_NAME}" if prefix else REPORT_NAME
    path = out / name
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    return [path]


# --------------------------------------------------------------------------
# 自检
# --------------------------------------------------------------------------

def selftest() -> list[str]:
    """断言本层的口径与边界，不联网、不读批次产物。"""
    problems: list[str] = []

    def expect(condition: bool, message: str) -> None:
        if not condition:
            problems.append(message)

    # 1. 状态词典来自 layers，且业务结论六个值齐全。
    expect(set(L.CONSISTENCY_ANOMALY) == {
        "order_reversed", "score_spread", "low_discrimination",
        "fact_conflict", "scale_drift", "not_verifiable"}, "CONSISTENCY_ANOMALY 被改动")
    expect(set(L.CONSISTENCY_OUTCOME) == {
        "reasonable", "review_required", "correction_proposed", "not_verifiable"},
        "CONSISTENCY_OUTCOME 被改动")
    expect(set(L.CONSISTENCY_BUSINESS) == {
        "ABSOLUTE_SCORE_REASONABLE", "RELATIVE_COMPARISON_REVIEW",
        "ABSOLUTE_SCORE_REVIEW", "GOLD_OR_VALIDATOR_REVIEW", "CONTRACT_REVIEW",
        "INSUFFICIENT_EVIDENCE"}, "CONSISTENCY_BUSINESS 被改动")
    # §11.1 六行的「首选处理」必须每一行都有，否则某类异常会带着空处置进人工池。
    expect(set(FIRST_ACTIONS) == set(L.CONSISTENCY_ANOMALY),
           "有异常类型没有对应的首选处理")
    expect(set(BIZ_BY_ANOMALY) == set(L.CONSISTENCY_ANOMALY),
           "有异常类型没有映射到业务结论")

    # 2. 本层不改分。不是因为"暂时没实现"，而是方案禁止。
    expect(APPLIES_CORRECTION is False, "本层被改成了会改分，违反 §11 定位")

    # 3. 未封存时不读绝对分、不出结论。这是本层唯一的硬前置。
    blocked = evaluate_batch(None, [{"run_id": "R1", "scores": {"P1": {
        "dimensions": [{"dimension": "L1_CORRECTNESS", "final_score": 5.0}]}}}])
    expect(blocked["layer1b_sealed"] is False, "无比较产物时仍声称首轮已封存")
    expect(blocked["verdicts"] == [] and blocked["anomalies"] == [],
           "首轮未封存却产出了结论")

    # 4. 封存判定：五个锚定字段任一非空即不封存。
    clean = {"groups": [{"comparison_id": "T-1", "rounds": [{"round": 1}]}]}
    expect(_first_round_is_sealed(clean)[0], "干净的首轮被判成未封存")
    for key in ("absolute_score", "prior_scores", "harness_identity",
                "original_score", "layer2_scores"):
        dirty = {"groups": [{"comparison_id": "T-1",
                             "rounds": [{"round": 1, key: 1}]}]}
        expect(not _first_round_is_sealed(dirty)[0],
               f"首轮带了 {key} 却仍被判成已封存")

    # 5. 标号 ↔ run_id 双向还原。
    labels = {"C01": "R-a", "C02": "R-b"}
    expect(_to_run_id("C01", labels, ["R-a", "R-b"]) == "R-a", "标号未还原成 run_id")
    expect(_to_run_id("R-a", labels, ["R-a", "R-b"]) == "R-a", "run_id 原样返回失败")
    expect(_to_run_id("C09", labels, ["R-a", "R-b"]) == "",
           "未知标号被当成了有效候选")
    expect(_to_run_id("", labels, []) == "", "空值未返回空串")

    # 6. 排序反向：相对更优但绝对分明显更低 -> order_reversed。
    comp = {"groups": [{
        "comparison_id": "T-1", "task_id": "T-1", "alignment_status": "strong_consensus",
        "rounds": [{"round": 1, "candidates": ["R-a", "R-b"],
                    "candidate_labels": {"C01": "R-a", "C02": "R-b"},
                    "overall": {"established_relations": [
                        {"better": "C01", "worse": "C02"}]}}]}]}
    def _abs(run_id, value, **kw):
        # 缺省记成 ``judge_consensus``：下面这些用例要验的是**判据本身**（分差大小
        # 怎么分类），不是产出方。产出方单列在闸门那几个用例里。
        kw.setdefault("composed", {"L1_CORRECTNESS": "judge_consensus"})
        return AbsoluteRecord(run_id=run_id, task_id="T-1",
                              dimensions={"L1_CORRECTNESS": value}, **kw)
    found, _ = detect_anomalies(relative_claims(comp), [], {
        "R-a": _abs("R-a", 2.0), "R-b": _abs("R-b", 4.0)})
    expect([a["anomaly"] for a in found] == ["order_reversed"],
           f"排序反向未被检出：{[a['anomaly'] for a in found]}")
    expect(found and found[0]["first_action"] == FIRST_ACTIONS["order_reversed"],
           "异常没带上 §11.1 的首选处理")

    # 7. 反向的反面：相对更优且分也确实更高，不得报异常。
    found, _ = detect_anomalies(relative_claims(comp), [], {
        "R-a": _abs("R-a", 4.5), "R-b": _abs("R-b", 2.0)})
    expect(not found, f"一致的情形被误报成异常：{[a['anomaly'] for a in found]}")

    # 8. 区分度不足：相对有先后但分接近 -> low_discrimination，且业务处置是
    #    "抽检档位"而不是"改分"。
    found, _ = detect_anomalies(relative_claims(comp), [], {
        "R-a": _abs("R-a", 3.0), "R-b": _abs("R-b", 3.0)})
    expect([a["anomaly"] for a in found] == ["low_discrimination"],
           f"区分度不足未被检出：{[a['anomaly'] for a in found]}")
    verdicts = evaluate_verdicts(found)
    expect(verdicts and verdicts[0].outcome == "review_required",
           "区分度不足被升级成了改分建议")

    # 9. 并列却分差明显 -> score_spread。
    spread_comp = {"groups": [{
        "comparison_id": "T-1", "task_id": "T-1", "alignment_status": "strong_consensus",
        "rounds": [{"round": 1, "candidates": ["R-a", "R-b"],
                    "candidate_labels": {"C01": "R-a", "C02": "R-b"},
                    "overall": {"ranking_groups": [["C01", "C02"]],
                                "established_relations": []}}]}]}
    found, _ = detect_anomalies([], confidence_claims(spread_comp), {
        "R-a": _abs("R-a", 5.0), "R-b": _abs("R-b", 2.0)})
    expect([a["anomaly"] for a in found] == ["score_spread"],
           f"并列却分差明显未被检出：{[a['anomaly'] for a in found]}")
    # 反过来：并列且分也一致，不得报异常。
    found, _ = detect_anomalies([], confidence_claims(spread_comp), {
        "R-a": _abs("R-a", 3.0), "R-b": _abs("R-b", 3.0)})
    expect(not found, "并列且分一致被误报成异常")

    # 10. 非首轮的关系不参与一致性检查：带锚定的轮次不能当基准。
    second = json.loads(json.dumps(comp))
    second["groups"][0]["rounds"][0]["round"] = 2
    expect(relative_claims(second) == [], "第二轮的关系被当成了首轮基准")

    # 11. 封顶维度不参与尺度比较：封顶是守门结果，不是评分尺度。留痕也要有——
    #     这条闸门原本就在，但一直是静默的。
    capped = _abs("R-a", 2.0, gated={"L1_CORRECTNESS": True})
    found, tail = detect_anomalies(relative_claims(comp), [], {
        "R-a": capped, "R-b": _abs("R-b", 4.0)})
    expect(not found, "被 HardGate 封顶的维度仍被拿去做尺度比较")
    expect(len(tail) == 1 and "封顶" in tail[0]["reason"],
           f"封顶维被静默丢弃，产物上看不出没核过：{tail}")

    # 12. 找不到绝对分 -> not_verifiable，且优先于其他结论。
    found, _ = detect_anomalies(relative_claims(comp), [], {"R-b": _abs("R-b", 4.0)})
    expect([a["anomaly"] for a in found] == ["not_verifiable"],
           f"缺绝对分未被判为不可核验：{[a['anomaly'] for a in found]}")
    outcome, business = _outcome_for(
        [{"anomaly": "order_reversed"}, {"anomaly": "not_verifiable"}])
    expect((outcome, business) == ("not_verifiable", "INSUFFICIENT_EVIDENCE"),
           "不可核验未优先于「发现了问题」：无法核验时其他结论也不成立")

    # 13. 没有异常时不产出 reasonable 条目：宁可产物短，也不要默认值。
    expect(evaluate_verdicts([]) == [], "无异常时仍然产出了结论条目")

    # 14. 事实冲突这一项必须显式记为 NOT_RUN，而不是从产物里消失。
    cov = _coverage([], [], sealed=True)
    expect(cov["checks"]["fact_conflict"] == "NOT_RUN",
           "事实冲突检查的状态不是 NOT_RUN（会被读成「已通过」）")
    expect(cov["checks"]["order_reversed"] == "RUN", "排序反向检查未被记为已执行")
    expect("fact_conflict" in cov["not_run_reason"], "未执行的理由没有随产物走")

    # 15. 阈值必须带「未审批」标记：方案正文没有给数，缺省值不是已批口径。
    th = _thresholds(DEFAULT_MATERIAL_GAP, DEFAULT_CLOSE_GAP)
    expect(th["approved"] is False, "未审批的阈值被标成了已审批")

    # 16. 产物文件名固定：validity 与报告按名读取。
    expect(REPORT_NAME == "layer1c_consistency.json", "产物文件名被改")

    # 17. P1 缺席时不回退 P2：两个视角口径不同，混用会让「在比哪个口径」无法回答。
    recs = absolute_records([{"run_id": "R-x", "scores": {"P2": {
        "dimensions": [{"dimension": "L1_CORRECTNESS", "final_score": 5.0}]}}}])
    expect(recs == {}, "P1 缺席时回退到了 P2")

    # 18. 量尺漂移：整批无区分度才报，样本太少不报。
    flat = {f"R-{i}": _abs(f"R-{i}", 3.0) for i in range(5)}
    found = detect_scale_drift([], flat)
    expect([a["anomaly"] for a in found] == ["scale_drift"],
           f"整批无区分度未被检出：{[a['anomaly'] for a in found]}")
    small = {f"R-{i}": _abs(f"R-{i}", 3.0) for i in range(2)}
    expect(detect_scale_drift([], small) == [], "样本不足时仍报了量尺漂移")
    varied = {f"R-{i}": _abs(f"R-{i}", float(i)) for i in range(5)}
    expect(detect_scale_drift([], varied) == [], "有区分度时误报了量尺漂移")

    # 19. judge_produced 闸门：判词是整体的，只能核由 Judge 打出的维度。
    #     用本轮实测的三例做回归——它们曾全部被报成 order_reversed，其中 7/9 是误报。
    def _abs_src(run_id, value, source, ownership=""):
        return AbsoluteRecord(
            run_id=run_id, task_id="T-1",
            dimensions={"L1_CORRECTNESS": value},
            sources={"L1_CORRECTNESS": ownership} if ownership else {},
            composed={"L1_CORRECTNESS": source})
    # validator_only：判词无信息量，闸门应挡下且报明原因（分差方向正是反向）。
    found, tail = detect_anomalies(relative_claims(comp), [], {
        "R-a": _abs_src("R-a", 0.0, "validator", "validator_only"),
        "R-b": _abs_src("R-b", 5.0, "validator", "validator_only")})
    expect(found == [], "Validator 独占维被拿判词核对，产出了指向 Judge 的误报")
    expect(len(tail) == 1 and tail[0]["dimension"] == "L1_CORRECTNESS",
           f"闸门挡下的维度没有留痕：{tail}")
    expect(tail[0]["better_source"] == "validator", "留痕没说明分的真实来源")
    expect(tail[0]["better_ownership"] == "validator_only", "留痕没带所有权口径")
    # hybrid 被上限压住：同理，分出自守门而不是 Judge。
    found, tail = detect_anomalies(relative_claims(comp), [], {
        "R-a": _abs_src("R-a", 0.0, "validator_cap", "hybrid"),
        "R-b": _abs_src("R-b", 5.0, "validator_cap", "hybrid")})
    expect(found == [] and len(tail) == 1, "被上限压住的维仍被拿去核相对关系")
    # judge_only 且 final_source=judge_consensus：这才是真信号，必须报出来。
    found, tail = detect_anomalies(relative_claims(comp), [], {
        "R-a": _abs_src("R-a", 1.5, "judge_consensus", "judge_only"),
        "R-b": _abs_src("R-b", 2.5, "judge_consensus", "judge_only")})
    expect([a["anomaly"] for a in found] == ["order_reversed"],
           f"Judge 自产维上的反向被闸门误挡：{[a['anomaly'] for a in found]}")
    expect(tail == [], "Judge 自产维被误记成跳过")
    # 一侧是 Judge 产的、另一侧不是：比的是两样东西，照样挡下。
    found, tail = detect_anomalies(relative_claims(comp), [], {
        "R-a": _abs_src("R-a", 0.0, "validator", "validator_only"),
        "R-b": _abs_src("R-b", 5.0, "judge_consensus", "judge_only")})
    expect(found == [] and len(tail) == 1, "一侧非 Judge 产的分仍被拿来比")
    # 并列组同样受闸门约束。
    found, tail = detect_anomalies([], confidence_claims(spread_comp), {
        "R-a": _abs_src("R-a", 5.0, "validator", "validator_only"),
        "R-b": _abs_src("R-b", 0.0, "validator", "validator_only")})
    expect(found == [] and len(tail) == 1, "并列组的非 Judge 维未被闸门挡下")
    # 闸门拦掉的量必须随产物走：不记的话，"没报异常"就会被读成"没异常"。
    cov = _coverage([], [], sealed=True, skipped=tail)
    expect(cov["judge_produced_gate"]["skipped"] == 1,
           "闸门拦下的维度数没有进产物")
    expect(cov["checks"]["judge_produced_gate"] == "SKIPPED",
           "闸门状态没被标成 SKIPPED")
    expect(cov["judge_produced_gate"]["items"], "拦下的维度明细没有进产物")
    expect(_coverage([], [], sealed=True)["checks"]["judge_produced_gate"] == "RUN",
           "没拦下任何维度时仍标成 SKIPPED")

    # 20. 量尺漂移不设这一闸门（看的是批内分布，谁产的都成立），但要说明产出方，
    #     否则 §11.1 的处置会指着一个由 Validator 定的维说"审两位 Judge 的尺度"。
    flat_src = {f"R-{i}": _abs_src(f"R-{i}", 3.0, "validator", "validator_only")
                for i in range(5)}
    drift = detect_scale_drift([], flat_src)
    expect([a["anomaly"] for a in drift] == ["scale_drift"],
           "量尺漂移被闸门误挡（它不是把相对关系核到绝对分上）")
    expect(drift and drift[0]["evidence"]["producers"] == ["validator"],
           "量尺漂移异常没说明这些分由谁产出")

    return problems


__all__ = [
    "SCHEMA_VERSION", "REPORT_NAME", "APPLIES_CORRECTION", "THRESHOLDS_APPROVED",
    "DEFAULT_MATERIAL_GAP", "DEFAULT_CLOSE_GAP", "FIRST_ACTIONS",
    "ACTIONABLE_ANOMALIES", "BIZ_BY_ANOMALY",
    "ConsistencyError", "RelativeClaim", "ConfidenceClaim", "AbsoluteRecord",
    "DimensionVerdict",
    "relative_claims", "confidence_claims", "absolute_records",
    "detect_anomalies", "detect_fact_conflicts", "detect_scale_drift",
    "evaluate_verdicts", "evaluate_batch", "write_report", "selftest",
]
