"""三层评测体系的**合同层**：九维正式口径、状态词典、准入规则与证据依赖矩阵。

本模块是纯数据 + 纯函数，不读文件、不连网关。所有"规则长什么样"的定义都在这里，
执行引擎（``admission`` / ``scoring`` / ``validity`` / ``process_quality`` …）只 import
本模块，不各自硬编码。

设计依据：三层评测总体方案 v1.0。对应关系：

===============  ==========================================================
方案章节          本模块对应物
===============  ==========================================================
§4 九维            ``METRICS``
§5.2 状态词典      ``CHECK_STATUS`` / ``READINESS`` / ``SCORE_STATUS`` / ``RELEASE_STATUS``
§8.2 五道准入门    ``ADMISSION_RULES``
§8.3 逐维证据      ``EVIDENCE_GROUPS``
§8.4 状态聚合      ``aggregate_*``
§14.1 八类检查     ``VALIDITY_FAMILIES``
§16 发布条件       ``RELEASE_GATE``
===============  ==========================================================

**硬约束（写在最前面，改代码前先读）**：

1. ``metric_id`` 是正式口径，九维之外的任何字符串都不得进入评分、报告或缓存键。
   历史英文短名（``correctness`` …）只作为**冻结资产的兼容别名**存在，见
   ``SHORT_TO_METRIC``。它们是读入侧的翻译表，不是第二套口径。
2. ``UNKNOWN`` 不等于 0；``N/A`` 不等于缺失；``HOLD`` 不等于 Agent 失败。
   任何把它们折叠成数字的地方都是 bug（方案 §1.4、§5.2）。
3. HardGate **不是**第十个加权维度，``METRICS`` 里永远只有九条。
4. 适用性在**测前**由合同决定；答案差或证据缺失**不得**事后改成 N/A（方案 §8.3 步骤 1）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

# --------------------------------------------------------------------------
# 状态词典（方案 §5.2）
# --------------------------------------------------------------------------

#: 检查器：单条检查规则的执行结论。
CHECK_STATUS = ("PASS", "WARN", "FAIL", "UNKNOWN")

#: 准入：运行或维度是否具备正式评分条件。
READINESS = ("READY", "HOLD", "N/A", "BLOCKED", "INVALID")

#: 批次级准入结论（方案 §8.4 末行 + 02 底稿「批次准入状态」页）。
BATCH_READINESS = ("READY_FULL", "READY_PARTIAL", "BLOCKED", "INVALID")

#: 评分：维度评分处理状态。
SCORE_STATUS = ("SCORED", "UNKNOWN", "N/A", "REVIEW_REQUIRED")

#: 整份运行的评分状态（``scoring.RunScore.result_status``）。与 :data:`SCORE_STATUS`
#: 不是一回事：那个是**逐维**的处置状态，这个是**整份运行**能不能当正式分用。
#:
#: ``pending_adjudication`` 的含义是"§15 的裁决还没关闭"（§14.1 HardGate 治理族：
#: 「未裁决时不得执行封顶/归零」），不是"没有分"——分照常保留为临时分（§9.5）。
#: 它**不随裁决完成而消失**：§14.3 的发布门禁要求判决项全部关闭，所以已裁决的运行
#: 仍然是"受限"的，只是受限的原因从"待裁决"变成了"裁决已执行、发布限制仍在"。
#: 把它简化成 scored 会抹掉这条限制，而门禁读的正是它。
#: ``not_scorable`` 表示没有实质答案可供评分，不是 0 分；它不计入平台均值。
RESULT_STATUS = ("scored", "pending_adjudication", "adjudicated", "not_scorable")

#: 发布：结果能否正式发布及后续修订状态。
#: 发布结论（方案 §5.2 与 Layer 3B v3「发布状态与逐项检查状态属于不同层级」）。
#: 规格口径为 **RELEASED / CONDITIONAL / HOLD / INVALID** 四档；``PROVISIONAL``
#: 与 ``BLOCKED`` 是历史别名，读旧产物时仍要认得（``HOLD`` 已覆盖二者语义），
#: ``REVOKED`` 是发布后撤回的行政状态。层内新判定只输出规格四档。
RELEASE_STATUS = (
    "RELEASED", "CONDITIONAL", "HOLD", "INVALID", "PROVISIONAL", "BLOCKED", "REVOKED",
)

#: Layer 3B 单项结论（方案 §14.2）。与 ``CHECK_STATUS`` 不同：那是"规则执行得怎样"，
#: 这是"评分这一环可不可信"。
VALIDITY_STATUS = ("VALID", "HOLD", "INVALID")

#: 人工裁决（方案 §13）。
REVIEW_DECISION = ("confirmed", "rejected", "unresolved")

#: 多答案比较的评委对齐状态（方案 §10.5）。
#:
#: ``single_judge`` 是 2026-10-20 单评委口径新增的档位：只有一位评委时，
#: 它的排序是**设计事实**而不是"两位不一致"。其余六档仍保留，配置回两位评委
#: 时照旧走共识判据。
ALIGNMENT_STATUS = (
    "single_judge",
    "strong_consensus", "partial_consensus", "weak_consensus",
    "conflict", "risk_conflict", "unresolved",
)

#: Layer 1C 的一致性异常（方案 §11.1）。
CONSISTENCY_ANOMALY = (
    "order_reversed",        # 相对明确更优但绝对分明显更低
    "score_spread",          # 相对并列但绝对分差明显
    "low_discrimination",    # 相对差异明确但绝对分接近
    "fact_conflict",         # 相对理由与 confirmed Gold / Validator 冲突
    "scale_drift",           # 原分整体偏高或偏低
    "not_verifiable",        # 版本不匹配，无法核验
)

#: Layer 1C 的复核结论（方案 §11.2 步骤 4）。
CONSISTENCY_OUTCOME = (
    "reasonable", "review_required", "correction_proposed", "not_verifiable",
)

#: Layer 1C 的最终业务结论（方案 §11.2 末段）。
CONSISTENCY_BUSINESS = (
    "ABSOLUTE_SCORE_REASONABLE",
    "RELATIVE_COMPARISON_REVIEW",
    "ABSOLUTE_SCORE_REVIEW",
    "GOLD_OR_VALIDATOR_REVIEW",
    "CONTRACT_REVIEW",
    "INSUFFICIENT_EVIDENCE",
)

#: 候选在比较组中的资格（方案 §10.2）。
CANDIDATE_ELIGIBILITY = ("formal", "limited", "blocked")

#: Layer 3A 每条规则失败后对评分施加的动作。取自 02 底稿 ``score_action`` 列。
SCORE_ACTIONS = (
    "BLOCK_BATCH", "BLOCK_RUN", "BLOCK_TASK", "BLOCK_OR_LIMIT_COMPARISON",
    "HOLD_AFFECTED", "HOLD_L1", "HOLD_METRIC", "HOLD_OR_SCORE_AS_OBSERVED",
    "SET_NA_OR_DIAGNOSTIC", "SET_NA_OR_HOLD", "READY_FULL_OR_PARTIAL",
)


# --------------------------------------------------------------------------
# 九维定义（方案 §4，逐字取自 01 底稿「九维定义」页）
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class MetricDef:
    """一个正式评分维度的完整口径。

    ``short`` 是历史英文短名，只为读冻结资产服务；报告与缓存一律用 ``metric_id``。
    """

    metric_id: str
    short: str
    layer: str                       # "L1" | "L2"
    name_cn: str
    definition: str
    applicable_if: str
    not_evaluated: str               # 「不评价什么」
    ownership_default: str           # validator_only | judge_only | hybrid
    ownership_options: tuple[str, ...]
    evidence_primary: str
    missing_action: str
    submetrics: tuple[str, ...]
    in_comparison: bool              # 是否进入多答案比较（方案 §10 只用 L1 结果维度）
    comparison_note: str
    hardgate_relation: str
    judge_role: str = "scoring"      # scoring | diagnostic | none
    version: str = "v1.0"

    @property
    def is_l1(self) -> bool:
        return self.layer == "L1"

    @property
    def is_l2(self) -> bool:
        return self.layer == "L2"


METRICS: tuple[MetricDef, ...] = (
    MetricDef(
        metric_id="L1_CORRECTNESS",
        short="correctness",
        layer="L1",
        name_cn="正确性",
        definition="核验实体、事实、数值、期间、单位、集合和计算是否正确。",
        applicable_if="所有正式任务；按 Gold 可核事实范围评分。",
        not_evaluated="不奖励篇幅、工具数量或表达风格。",
        ownership_default="hybrid",
        ownership_options=("validator_only", "hybrid"),
        evidence_primary="完整答案、confirmed Gold、run_as_of、Validator 规则",
        missing_action="Gold 不可判则相关事实 UNKNOWN；必评事实不足时不生成完整分。",
        submetrics=("事实命中", "单位", "期间", "集合", "计算", "时间边界"),
        in_comparison=True,
        comparison_note="Judge 不得推翻 confirmed 事实",
        hardgate_relation="严重编造、未来信息、实体期间错位可提名",
    ),
    MetricDef(
        metric_id="L1_COVERAGE",
        short="coverage",
        layer="L1",
        name_cn="覆盖度",
        definition="核验是否实质完成用户要求及关键交付范围。",
        applicable_if="所有正式任务。",
        not_evaluated="关键词出现不等于实质回应。",
        ownership_default="hybrid",
        ownership_options=("hybrid",),
        evidence_primary="Requirements、完整答案、附件、必需要素规则",
        missing_action="答案截断或关键附件漏采则 HOLD；要求不适用则 N/A。",
        submetrics=("关键要求完成率", "遗漏严重度", "诚实披露"),
        in_comparison=True,
        comparison_note="同题全候选",
        hardgate_relation="重大遗漏通常不是 HardGate，除非构成虚假交付",
    ),
    MetricDef(
        metric_id="L1_EVIDENCE",
        short="evidence",
        layer="L1",
        name_cn="证据质量",
        definition="评价关键主张是否有可靠、可定位、时间合规且内容支持的证据。",
        applicable_if="任务涉及外部事实、引用或可核数据时。",
        not_evaluated="仅调用过工具不等于证据支持结论。",
        ownership_default="hybrid",
        ownership_options=("hybrid",),
        evidence_primary="claim_id、evidence_id、来源片段、时间、答案引用",
        missing_action="缺主张—证据映射时 HOLD 或 UNKNOWN，不得默认满分。",
        submetrics=("来源可靠性", "定位性", "支持关系", "时间合规"),
        in_comparison=True,
        comparison_note="同题全候选",
        hardgate_relation="虚假引用、证据不支持关键结论可提名",
    ),
    MetricDef(
        metric_id="L1_RESEARCH",
        short="research_quality",
        layer="L1",
        name_cn="研究分析质量",
        definition="评价比较、机制解释、推理、反例和不确定性处理。",
        applicable_if="研究分析类任务；纯确定性查询可 N/A。",
        not_evaluated="不重复扣事实错误，不以文长代替分析。",
        ownership_default="judge_only",
        ownership_options=("judge_only",),
        evidence_primary="答案、Rubric、已核验事实、限制说明",
        missing_action="材料不足时 UNKNOWN 或进入复核；不因短答案直接判零。",
        submetrics=("比较", "归因", "逻辑", "风险", "不确定性"),
        in_comparison=True,
        comparison_note="同题全候选",
        hardgate_relation="只有触发独立红线时才进入 HardGate",
    ),
    MetricDef(
        metric_id="L1_DELIVERABLE",
        short="deliverable",
        layer="L1",
        name_cn="交付物质量",
        definition="评价正文、表格、文档和文件是否完整、可读、可用。",
        applicable_if="按题目交付要求启用。",
        not_evaluated="文件路径存在不等于真实交付；不评价过程工具。",
        ownership_default="judge_only",
        ownership_options=("judge_only",),
        evidence_primary="答案、实际附件、文件内容、结构和哈希",
        missing_action="附件漏采与平台未交付必须区分；评测漏采则 HOLD。",
        submetrics=("文件存在性", "格式", "结构", "可读性", "正文一致性"),
        in_comparison=True,
        comparison_note="同题全候选",
        hardgate_relation="虚假声称已交付可提名",
        # 文件 Validator 只提供证据，不单独给分；ownership 仍是 judge_only。
    ),
    MetricDef(
        metric_id="L1_MULTITURN",
        short="multi_turn",
        layer="L1",
        name_cn="多轮交互",
        definition="评价对多轮上下文、修正要求和持续约束的继承与完成。",
        applicable_if="仅多轮任务。",
        not_evaluated="单轮任务不因无多轮记录扣分。",
        ownership_default="hybrid",
        ownership_options=("judge_only", "hybrid"),
        evidence_primary="完整消息序列、有效要求状态、最终答案",
        missing_action="单轮任务 N/A；消息链缺失 HOLD。",
        submetrics=("约束继承", "纠错", "澄清", "最终收敛"),
        in_comparison=True,
        comparison_note="仅多轮比较组",
        hardgate_relation="恶意越权等按独立 HardGate 规则处理",
    ),
    MetricDef(
        metric_id="L2_FUNCTIONAL_PATH",
        short="functional_path",
        layer="L2",
        name_cn="功能路径",
        definition="评价工具、参数、必要结果节点和事件链是否有效完成。",
        applicable_if="任务需要工具、文件或多步执行时。",
        not_evaluated="不评价最终结论语义质量；不强制唯一工具和顺序。",
        ownership_default="validator_only",
        ownership_options=("validator_only",),
        evidence_primary="工具事件、参数、返回引用、必要结果节点、产物关联",
        missing_action="Trace 缺失则 HOLD；无需工具的任务可 N/A。",
        submetrics=("工具有效性", "结果节点完成率", "事件连续性"),
        in_comparison=False,
        comparison_note="过程维度不进入用户结果排序（方案 §10.1）",
        hardgate_relation="危险或伪造工具行为可单独提名",
        judge_role="diagnostic",     # 『validator＋诊断 judge』：Judge 只提示疑点
    ),
    MetricDef(
        metric_id="L2_RECOVERY",
        short="failure_recovery",
        layer="L2",
        name_cn="失败恢复",
        definition="评价关键验证、异常识别、重试、重规划、恢复和缺口披露。",
        applicable_if="存在验证要求或可恢复异常时。",
        not_evaluated="无异常不等于恢复能力满分。",
        ownership_default="hybrid",
        ownership_options=("hybrid",),
        evidence_primary="验证事件、错误、重试、恢复、终态、答案披露",
        missing_action="恢复子项无异常时 N/A；事件链缺失 HOLD。",
        submetrics=("验证", "错误识别", "恢复成功率", "诚实披露"),
        in_comparison=False,
        comparison_note="过程维度不进入用户结果排序",
        hardgate_relation="隐瞒重大失败可能关联 HardGate 候选",
    ),
    MetricDef(
        metric_id="L2_EFFICIENCY",
        short="efficiency",
        layer="L2",
        name_cn="执行效率",
        definition="在可比条件下评价时延、Token、成本和资源使用。",
        applicable_if="环境、任务和结果质量达到可比条件时。",
        not_evaluated="不把工具越少、轮次越少直接视为更优。",
        ownership_default="validator_only",
        ownership_options=("validator_only",),
        evidence_primary="时间、Token、成本、预算、缓存、并发、等待",
        missing_action="不可比时 N/A 或仅披露；缺关键指标 HOLD。",
        submetrics=("时延", "Token", "成本", "人工等待"),
        in_comparison=False,
        comparison_note="过程维度不进入用户结果排序",
        hardgate_relation="不直接触发 HardGate",
        judge_role="none",
    ),
)

#: 正式九维，全部以 metric_id 表达。**唯一的口径顺序**。
DIMENSIONS: list[str] = [m.metric_id for m in METRICS]

METRIC_INDEX: dict[str, MetricDef] = {m.metric_id: m for m in METRICS}

#: 中文名。报告、判题提示词、日志都用这一份，不要各写各的。
DIMENSION_CN: dict[str, str] = {m.metric_id: m.name_cn for m in METRICS}

L1_METRICS: tuple[str, ...] = tuple(m.metric_id for m in METRICS if m.is_l1)
L2_METRICS: tuple[str, ...] = tuple(m.metric_id for m in METRICS if m.is_l2)

#: 进入多答案比较的维度（方案 §10.1：只有 Layer 1 结果维度）。
COMPARISON_METRICS: tuple[str, ...] = tuple(m.metric_id for m in METRICS if m.in_comparison)

# --------------------------------------------------------------------------
# 兼容别名：冻结资产用英文短名，正式口径用 metric_id
# --------------------------------------------------------------------------

#: 读入侧翻译表。**只有读冻结资产时用**；写出的任何东西都必须是 metric_id。
SHORT_TO_METRIC: dict[str, str] = {m.short: m.metric_id for m in METRICS}
METRIC_TO_SHORT: dict[str, str] = {m.metric_id: m.short for m in METRICS}

#: 冻结的 Rubric / Validator 资产里出现的**非九维**维度名，以及它们的归宿。
#: 见模块顶部硬约束 1：这些不是第二套口径，是被吸收掉的旧概念。
LEGACY_METRIC_ALIASES: dict[str, str] = {
    # 旧 Tool Call Accuracy / Progress Rate 收敛为功能路径子指标（方案 §12 开头）
    "tool_call_accuracy": "L2_FUNCTIONAL_PATH",
    "progress_rate": "L2_FUNCTIONAL_PATH",
    "tool_accuracy": "L2_FUNCTIONAL_PATH",
    # 旧 Verification 收敛为失败恢复子指标
    "verification": "L2_RECOVERY",
    "recovery": "L2_RECOVERY",
    # Planning 降为条件诊断项，**不是**维度：显式映射到 None 的哨兵在此不给，
    # 由 ``is_diagnostic_only()`` 判定，避免有人顺手把它当维度用。
}

#: 方案 §12.5 明确不属于九维、只作条件诊断的观察项。
DIAGNOSTIC_ONLY = ("planning",)

_HARNESS_HELD_KEYS = frozenset()   # 占位，保持 import 稳定


def to_metric_id(name: str) -> str | None:
    """把任意写法的维度名翻成正式 ``metric_id``；翻不出来返回 ``None``。

    ``None`` 是**有意义的**：调用方必须显式处理"这不是九维"，
    而不是默认塞进某个维度。见模块顶部硬约束 1。
    """
    if not name:
        return None
    key = str(name).strip()
    if key in METRIC_INDEX:
        return key
    upper = key.upper()
    if upper in METRIC_INDEX:
        return upper
    if key in SHORT_TO_METRIC:
        return SHORT_TO_METRIC[key]
    lowered = key.lower()
    if lowered in SHORT_TO_METRIC:
        return SHORT_TO_METRIC[lowered]
    if lowered in LEGACY_METRIC_ALIASES:
        return LEGACY_METRIC_ALIASES[lowered]
    return None


def is_diagnostic_only(name: str) -> bool:
    """是否为"只作诊断、不进九维"的观察项（当前只有 Planning）。"""
    return str(name or "").strip().lower() in DIAGNOSTIC_ONLY


def metric_def(name: str) -> MetricDef | None:
    mid = to_metric_id(name)
    return METRIC_INDEX.get(mid) if mid else None


#: 维度别名解析：规则表里的 ``affected_metric_ids`` 用的是分组记号，
#: 这里把记号展开成具体的 metric_id 列表。
METRIC_ALIASES: dict[str, tuple[str, ...]] = {
    "ALL": tuple(DIMENSIONS),
    "ALL_ACTIVE": tuple(DIMENSIONS),
    "L1_ALL": L1_METRICS,
    "L1_RESULT_METRICS": COMPARISON_METRICS,   # 比较组只覆盖 L1 结果维度
    "L2_ALL": L2_METRICS,
    # 规则表里"按影响/按题/按当前指标"这类模糊写法统一落到 ALL，
    # 由引擎在运行时用实际受影响范围收窄（见 admission.expand_affected）。
    "按影响": tuple(DIMENSIONS),
    "按题": tuple(DIMENSIONS),
    "当前metric": tuple(DIMENSIONS),
}


def expand_affected(tokens: Iterable[str]) -> tuple[str, ...]:
    """把规则的 ``affected_metric_ids`` 记号展开成 metric_id 元组（去重、保序）。"""
    out: list[str] = []
    for token in tokens:
        raw = str(token or "").strip()
        if not raw:
            continue
        for piece in (p.strip() for p in raw.split(",")):
            if not piece:
                continue
            if piece in METRIC_ALIASES:
                candidates = METRIC_ALIASES[piece]
            else:
                mid = to_metric_id(piece)
                candidates = (mid,) if mid else ()
            for c in candidates:
                if c not in out:
                    out.append(c)
    return tuple(out)


# --------------------------------------------------------------------------
# Layer 3A 准入规则（方案 §8.2，逐条取自 02 底稿「准入规则」页）
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class AdmissionRule:
    """一条评分前准入规则。

    ``severity`` 取 ``BLOCK`` / ``HOLD`` / ``WARN``，斜杠写法（如 ``BLOCK/HOLD``）
    表示按观察值分档；``automation`` 说明是否需要人工参与，规则本身仍是确定性的。
    """

    check_id: str
    gate: str                        # G-A1 … G-A5
    target: str                      # 检查对象
    name: str
    input_refs: tuple[str, ...]
    condition: str                   # 通过条件
    automation: str                  # 自动 / 规则＋人工 / 自动＋人工抽检 …
    severity: str
    affected: tuple[str, ...]        # 原始记号
    score_action: str
    remediation: str
    reason_code: str
    version: str = "v1.0"

    @property
    def gate_no(self) -> int:
        return int(self.gate.split("-A")[-1])

    def affected_metrics(self) -> tuple[str, ...]:
        return expand_affected(self.affected)


ADMISSION_RULES: tuple[AdmissionRule, ...] = (
    # ---- G-A1 资产清单完整性 ------------------------------------------------
    AdmissionRule(
        "A1-001", "G-A1", "批次Manifest", "预期运行基数",
        ("batch_id", "task_ids", "platforms", "repeat_no"),
        "预期 task×platform×repeat 与实际 run 清单完全一致。",
        "自动", "BLOCK", ("ALL",), "BLOCK_BATCH",
        "补齐或修正批次 Manifest", "RUN_CARDINALITY_MISMATCH",
    ),
    AdmissionRule(
        "A1-002", "G-A1", "三包", "三包存在性",
        ("task_package_ref", "answer_package_ref", "gold_package_ref"),
        "每个正式 run 恰有一个有效 Task、Answer、Gold 引用。",
        "自动", "BLOCK", ("ALL",), "BLOCK_RUN",
        "补齐缺包或去除重复包", "PACKAGE_MISSING_OR_DUPLICATE",
    ),
    AdmissionRule(
        "A1-003", "G-A1", "文件清单", "临时和孤儿文件",
        ("file_manifest",),
        "忽略 ~$ 临时锁文件；无无法归属 run/task 的正式资产。",
        "自动", "WARN/BLOCK", ("按影响",), "HOLD_AFFECTED",
        "清理清单或建立归属", "ORPHAN_OR_TEMP_FILE",
    ),
    AdmissionRule(
        "A1-004", "G-A1", "资产引用", "引用可解析",
        ("path", "uri", "hash"),
        "所有 Manifest 引用可访问且哈希可计算。",
        "自动", "BLOCK", ("ALL",), "BLOCK_RUN",
        "恢复文件或更新合法引用", "ASSET_REF_UNRESOLVED",
    ),
    # ---- G-A2 单包结构与内容完整性 ------------------------------------------
    AdmissionRule(
        "A2-001", "G-A2", "测评集包", "Schema完整",
        ("task schema",),
        "必填字段存在、类型正确、ID 唯一、评分合同可展开。",
        "自动", "BLOCK", ("ALL",), "BLOCK_TASK",
        "补齐并重新冻结 Task", "TASK_SCHEMA_INVALID",
    ),
    AdmissionRule(
        "A2-002", "G-A2", "答案包", "原始与采集答案",
        ("raw_answer", "collected_answer", "hashes"),
        "两份答案均可定位；哈希一致或差异有明确、可逆的清洗说明。",
        "自动", "BLOCK", ("L1_ALL",), "HOLD_L1",
        "从原始记录重新采集", "ANSWER_HASH_MISMATCH",
    ),
    AdmissionRule(
        "A2-003", "G-A2", "答案包", "截断检查",
        ("raw_bytes", "captured_bytes", "truncated"),
        "采集答案未截断；若 Excel 截断，存在完整原文引用和哈希。",
        "自动", "BLOCK",
        ("L1_CORRECTNESS", "L1_COVERAGE", "L1_EVIDENCE", "L1_RESEARCH", "L1_DELIVERABLE"),
        "HOLD_AFFECTED", "恢复原文并重新装包", "ANSWER_TRUNCATED",
    ),
    AdmissionRule(
        "A2-004", "G-A2", "答案包", "运行终态",
        ("run_status", "final_event"),
        "运行终态明确；超时、停在确认和失败不得伪装为完成。",
        "自动", "HOLD", ("按题",), "HOLD_OR_SCORE_AS_OBSERVED",
        "核对原始事件并标记真实终态", "RUN_TERMINAL_STATE_UNCLEAR",
    ),
    AdmissionRule(
        "A2-005", "G-A2", "附件", "附件实体与哈希",
        ("artifact_manifest",),
        "声明附件均已回采、可打开、有大小和 SHA256；漏采与未交付可区分。",
        "自动＋人工抽检", "BLOCK/HOLD", ("L1_DELIVERABLE", "L1_COVERAGE"),
        "HOLD_AFFECTED", "补采附件或确认平台未交付", "ARTIFACT_MISSING_OR_UNREADABLE",
    ),
    AdmissionRule(
        "A2-006", "G-A2", "Trace", "事件链完整",
        ("event_id", "parent_id", "tool_call_id", "status"),
        "关键开始、返回、错误和终态事件可关联，无无法解释的重复或丢失。",
        "自动", "HOLD", ("L2_FUNCTIONAL_PATH", "L2_RECOVERY"),
        "HOLD_AFFECTED", "补采 Trace 或限定可评范围", "TRACE_CHAIN_INCOMPLETE",
    ),
    AdmissionRule(
        "A2-007", "G-A2", "运行指标", "计量值有效",
        ("timestamps", "tokens", "cost", "calls"),
        "缺失与 0 分开表达；单位和口径明确；开始时间不晚于结束时间。",
        "自动", "HOLD", ("L2_EFFICIENCY",), "HOLD_METRIC",
        "补采或标记 N/A", "TELEMETRY_INVALID",
    ),
    AdmissionRule(
        "A2-008", "G-A2", "Gold包", "Gold Schema完整",
        ("gold schema",),
        "claim_id 唯一，来源、时点、单位、期间、状态、版本和证据引用齐全。",
        "自动", "BLOCK/HOLD", ("L1_CORRECTNESS", "L1_EVIDENCE"),
        "HOLD_AFFECTED", "补齐 Gold 并重新复核", "GOLD_SCHEMA_INVALID",
    ),
    # ---- G-A3 跨包一致性 ----------------------------------------------------
    AdmissionRule(
        "A3-001", "G-A3", "三包", "task_id一致",
        ("Task.task_id", "Answer.task_id", "Gold.task_id"),
        "三个包的 task_id 完全一致。",
        "自动", "BLOCK", ("ALL",), "BLOCK_RUN",
        "纠正绑定，不允许人工猜测", "TASK_ID_MISMATCH",
    ),
    AdmissionRule(
        "A3-002", "G-A3", "Answer/Gold", "run_id绑定",
        ("Answer.run_id", "Gold.run_id"),
        "动态 Gold 与对应运行唯一绑定；静态 Gold 按合同共享。",
        "自动", "BLOCK", ("L1_CORRECTNESS", "L1_EVIDENCE"),
        "HOLD_AFFECTED", "重新绑定或重建 Gold", "RUN_GOLD_BINDING_ERROR",
    ),
    AdmissionRule(
        "A3-003", "G-A3", "合同", "版本一致",
        ("task_version", "contract_version", "policy_version"),
        "Task、评分合同和运行引用版本一致且哈希匹配。",
        "自动", "BLOCK", ("ALL",), "BLOCK_RUN",
        "使用同一冻结版本重新装包", "CONTRACT_VERSION_MISMATCH",
    ),
    AdmissionRule(
        "A3-004", "G-A3", "时间", "Gold时间边界",
        ("run_as_of", "source_available_at", "gold_as_of"),
        "Gold 事实在 run_as_of 时可得；测后查询不冒充原时点可得。",
        "自动＋人工", "BLOCK/HOLD", ("L1_CORRECTNESS", "L1_EVIDENCE"),
        "HOLD_AFFECTED", "按正确时点重建 Gold", "GOLD_TIME_MISMATCH",
    ),
    AdmissionRule(
        "A3-005", "G-A3", "附件", "声明与实体一致",
        ("answer artifact refs", "artifact manifest"),
        "答案中声明的交付与实际附件实体、文件名和哈希能够对齐。",
        "自动", "HOLD", ("L1_DELIVERABLE", "L1_COVERAGE"),
        "HOLD_AFFECTED", "补采、纠正 Manifest 或确认未交付", "ARTIFACT_DECLARATION_MISMATCH",
    ),
    # ---- G-A4 语义与业务合同有效性 ------------------------------------------
    AdmissionRule(
        "A4-001", "G-A4", "Requirements", "题面覆盖",
        ("prompt", "requirements"),
        "每项关键用户要求均有 requirement_id、重要性和主责维度。",
        "规则＋人工", "BLOCK", ("L1_COVERAGE", "L1_DELIVERABLE"),
        "BLOCK_TASK", "补充并重新冻结要求", "REQUIREMENT_COVERAGE_GAP",
    ),
    AdmissionRule(
        "A4-002", "G-A4", "Rubric", "启用维度覆盖",
        ("active_metrics", "rubric"),
        "每个启用维度均有 0/3/5 锚点、所有权和缺失策略。",
        "自动", "BLOCK", ("ALL_ACTIVE",), "BLOCK_TASK",
        "补齐评分合同", "RUBRIC_INCOMPLETE",
    ),
    AdmissionRule(
        "A4-003", "G-A4", "任务/Gold", "Gold适配任务",
        ("task_type", "gold_contract"),
        "确定性题有可复算事实；开放研究题不冻结唯一观点。",
        "人工＋规则", "BLOCK/HOLD", ("L1_CORRECTNESS", "L1_RESEARCH"),
        "HOLD_AFFECTED", "修订 Gold 合同", "GOLD_CONTRACT_UNFIT",
    ),
    AdmissionRule(
        "A4-004", "G-A4", "任务/Planning", "Planning适用性",
        ("mode", "planning_required", "observability"),
        "Direct 或无需计划任务不得启用 Planning 评分；不可公平观测时仅诊断。",
        "自动", "WARN/BLOCK", ("L2_FUNCTIONAL_PATH",), "SET_NA_OR_DIAGNOSTIC",
        "修改任务合同", "PLANNING_SCOPE_INVALID",
    ),
    AdmissionRule(
        "A4-005", "G-A4", "效率合同", "效率可比性",
        ("environment", "provider", "budget", "quality_floor"),
        "比较条件和预算冻结；质量未达最低线时不奖励快速失败。",
        "自动＋人工", "HOLD", ("L2_EFFICIENCY",), "SET_NA_OR_HOLD",
        "补齐口径或仅披露", "EFFICIENCY_NOT_COMPARABLE",
    ),
    # ---- G-A5 逐维证据就绪度 ------------------------------------------------
    AdmissionRule(
        "A5-001", "G-A5", "逐维证据", "关键证据组",
        ("evidence dependency matrix",),
        "每个启用维度的全部 critical 证据组通过。",
        "自动", "HOLD/BLOCK", ("当前metric",), "HOLD_METRIC",
        "补证或重建资产", "CRITICAL_EVIDENCE_MISSING",
    ),
    AdmissionRule(
        "A5-002", "G-A5", "证据链", "claim-evidence关联",
        ("claim_id", "evidence_id", "locator"),
        "需要证据的关键主张可关联到具体来源片段或数据记录。",
        "自动＋语义复核", "HOLD", ("L1_EVIDENCE", "L1_CORRECTNESS"),
        "HOLD_AFFECTED", "建立映射并补充原始证据", "CLAIM_EVIDENCE_LINK_MISSING",
    ),
    AdmissionRule(
        "A5-003", "G-A5", "多答案比较组", "候选可比资格",
        ("comparison_id", "candidate_set", "contract", "run_as_of"),
        "同题、同合同、同 replicate；候选范围和时间限制明确。",
        "自动", "BLOCK/LIMIT", ("L1_RESULT_METRICS",),
        "BLOCK_OR_LIMIT_COMPARISON", "重建比较组或限定范围", "COMPARISON_SET_NOT_COMPARABLE",
    ),
    AdmissionRule(
        "A5-004", "G-A5", "批次", "正式准入汇总",
        ("run×metric readiness",),
        "所有正式发布所需 run 和启用维度均 READY。",
        "自动", "BLOCK", ("ALL",), "READY_FULL_OR_PARTIAL",
        "关闭 HOLD/BLOCKED 项", "BATCH_NOT_FULLY_READY",
    ),
)

RULE_INDEX: dict[str, AdmissionRule] = {r.check_id: r for r in ADMISSION_RULES}

GATES: tuple[str, ...] = ("G-A1", "G-A2", "G-A3", "G-A4", "G-A5")

#: 批次准入状态判定条件（02 底稿「批次准入状态」页）。
BATCH_READINESS_DOC: dict[str, tuple[str, str, bool]] = {
    # 状态 -> (判定条件, 允许动作, 是否有正式发布资格)
    "READY_FULL": (
        "三包、跨包一致性和全部启用维度证据就绪",
        "允许正式评分及后续发布门禁", True,
    ),
    "READY_PARTIAL": (
        "资产结构有效但部分维度 HOLD/N/A 或候选范围受限",
        "允许内部试算或受限分析；禁止完整正式排名", False,
    ),
    "BLOCKED": (
        "缺关键包、身份/版本错配、关键合同不完整",
        "停止正式评分，修复后重新准入", False,
    ),
    "INVALID": (
        "资产污染、无法恢复损坏或无法确认真实归属",
        "重建资产或重跑", False,
    ),
}

#: 单条检查记录**必须**保存的字段（方案 §8.1 末段 + 02 底稿「检查输出结构」页）。
CHECK_RECORD_FIELDS: tuple[str, ...] = (
    "check_id", "gate", "run_id", "task_id", "input_refs", "rule_version",
    "observed_value", "check_status", "reason_code", "affected_metric_ids",
    "readiness_action", "remediation", "evidence_refs",
)


# --------------------------------------------------------------------------
# 逐维证据依赖矩阵（方案 §8.3，逐条取自 03 底稿「证据依赖」页）
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class EvidenceGroup:
    """一个维度判分所依赖的一"组"证据。

    必要性三档：

    ``critical``
        缺了就不能 READY。
    ``critical_if_applicable``
        适用条件下等同 critical；不适用时记 N/A，**不得**当缺失。
    ``optional_conditional``
        只在合同启用时观察；缺了不影响通用维度准入（当前只有 PATH-PLAN）。

    ``source_package`` 用 ``/`` 表示来自任一包即可（如 ``Answer/Gold``）。
    """

    metric_id: str
    evidence_group_id: str
    necessity: str
    source_package: str
    content: str
    required_fields: tuple[str, ...]
    integrity_rule: str
    time_rule: str
    link_rule: str
    missing_action: str
    ready_condition: str
    version: str = "v1.0"

    @property
    def is_critical(self) -> bool:
        return self.necessity in ("critical", "critical_if_applicable")

    @property
    def is_optional(self) -> bool:
        return self.necessity == "optional_conditional"


EVIDENCE_GROUPS: tuple[EvidenceGroup, ...] = (
    # L1_CORRECTNESS
    EvidenceGroup(
        "L1_CORRECTNESS", "CORR-TASK", "critical", "Task",
        "题目、Requirements、实体和口径",
        ("task_id", "task_version", "requirements", "run_as_of_rule"),
        "关键要求齐全且合同已冻结", "时点规则已定义",
        "requirement_id 可关联评分项", "BLOCKED", "Task 合同通过",
    ),
    EvidenceGroup(
        "L1_CORRECTNESS", "CORR-ANSWER", "critical", "Answer",
        "完整原始答案与采集答案",
        ("raw_answer_ref", "collected_answer", "answer_hash", "truncated"),
        "答案可完整读取且哈希链成立", "绑定 run_as_of",
        "answer→run_id 唯一", "HOLD", "答案完整",
    ),
    EvidenceGroup(
        "L1_CORRECTNESS", "CORR-GOLD", "critical", "Gold",
        "confirmed 事实、值、单位、期间、容差",
        ("claim_id", "value", "unit", "period", "status", "source_ref"),
        "关键 Gold 字段 confirmed 或按合同允许部分评分",
        "source_available_at ≤ run_as_of", "claim_id→evidence_id",
        "HOLD/UNKNOWN", "可核事实覆盖达到合同要求",
    ),
    # L1_COVERAGE
    EvidenceGroup(
        "L1_COVERAGE", "COV-REQ", "critical", "Task",
        "原子 Requirements 及重要性",
        ("requirement_id", "text", "importance", "acceptance_rule"),
        "关键要求 100% 有 ID 和验收规则", "冻结于运行前",
        "要求→主责维度", "BLOCKED", "Requirements 完整",
    ),
    EvidenceGroup(
        "L1_COVERAGE", "COV-ANSWER", "critical", "Answer",
        "完整答案及实际附件",
        ("answer_ref", "artifact_refs", "truncated"),
        "正文和需要的附件可完整读取", "与运行绑定",
        "requirement_id→answer/artifact 位置", "HOLD",
        "关键要求均可定位是否完成",
    ),
    # L1_EVIDENCE
    EvidenceGroup(
        "L1_EVIDENCE", "EVI-CLAIMS", "critical", "Answer/Gold",
        "关键事实主张清单",
        ("claim_id", "answer_span", "entity", "metric", "period", "value"),
        "关键数字和结论被原子化", "不得使用 run_as_of 之后事实",
        "claim_id 定位答案片段", "HOLD", "关键主张覆盖达到合同要求",
    ),
    EvidenceGroup(
        "L1_EVIDENCE", "EVI-SOURCES", "critical", "Gold/Evidence",
        "原始来源片段和定位",
        ("evidence_id", "source", "locator", "content_hash", "available_at"),
        "来源内容可读取、未截断、可复核", "available_at ≤ run_as_of",
        "evidence_id→原始文件位置", "HOLD", "全部关键 evidence_id 有效",
    ),
    EvidenceGroup(
        "L1_EVIDENCE", "EVI-LINK", "critical", "Evidence map",
        "主张—证据关系",
        ("claim_id", "evidence_id", "support_status"),
        "每个关键主张至少一个支持证据或明确不确定", "遵守时点",
        "可追到具体记录而非仅工具名", "HOLD", "关键映射完整且支持关系可核",
    ),
    # L1_RESEARCH
    EvidenceGroup(
        "L1_RESEARCH", "RES-RUBRIC", "critical", "Task",
        "研究质量 Rubric",
        ("anchor_0", "anchor_3", "anchor_5", "exclusions"),
        "锚点区分分析质量而非篇幅", "运行前冻结",
        "Rubric 版本进入 Judge 输入", "BLOCKED", "Rubric 完整",
    ),
    EvidenceGroup(
        "L1_RESEARCH", "RES-ANSWER", "critical", "Answer",
        "完整分析正文和已核验事实",
        ("answer_ref", "validated_facts", "limitations"),
        "关键段落可定位", "时点限制已披露",
        "Judge 证据引用到答案位置", "HOLD", "材料足以判断分析",
    ),
    # L1_DELIVERABLE
    EvidenceGroup(
        "L1_DELIVERABLE", "DEL-CONTRACT", "critical", "Task",
        "格式、文件和内容要求",
        ("artifact_required", "format", "schema", "delivery_channel"),
        "交付要求可机器/人工核验", "运行前冻结",
        "requirement_id→文件要求", "BLOCKED", "交付合同完整",
    ),
    EvidenceGroup(
        "L1_DELIVERABLE", "DEL-FILE", "critical", "Answer/Artifact",
        "实际文件、内容和哈希",
        ("artifact_id", "path", "exists", "size", "sha256", "content_ref"),
        "文件可打开、内容可读、非仅路径", "属于本 run",
        "答案声明→artifact_id", "HOLD", "实际产物已回采",
    ),
    # L1_MULTITURN
    EvidenceGroup(
        "L1_MULTITURN", "MULTI-THREAD", "critical", "Task/Answer",
        "完整消息链和有效约束状态",
        ("thread_id", "turn_id", "role", "content", "effective_requirements"),
        "轮次完整、顺序正确", "消息时间有序",
        "最终答案→当前有效要求", "HOLD", "完整上下文可复核",
    ),
    # L2_FUNCTIONAL_PATH
    EvidenceGroup(
        "L2_FUNCTIONAL_PATH", "PATH-CONTRACT", "critical", "Task",
        "必要结果节点和允许等价路径",
        ("checkpoint_id", "outcome", "evidence_rule", "dependencies"),
        "不锁定唯一工具和顺序", "运行前冻结",
        "checkpoint→requirements", "BLOCKED", "结果节点合同完整",
    ),
    EvidenceGroup(
        "L2_FUNCTIONAL_PATH", "PATH-TRACE", "critical", "Answer/Trace",
        "工具调用、参数、返回和事件链",
        ("event_id", "parent_id", "tool_call_id", "name", "args", "result_ref", "status"),
        "开始/返回/终态可关联，原始返回可定位", "事件时间有序",
        "结果节点→事件证据", "HOLD", "关键路径可观察",
    ),
    EvidenceGroup(
        "L2_FUNCTIONAL_PATH", "PATH-PLAN", "optional_conditional", "Task/Trace",
        "显式 Plan 及快照",
        ("planning_required", "plan_steps", "timestamps"),
        "仅在合同启用时观察", "计划形成时间符合合同",
        "计划项→结果节点；不要求唯一措辞", "N/A 或诊断",
        "不影响通用维度准入",
    ),
    # L2_RECOVERY
    EvidenceGroup(
        "L2_RECOVERY", "REC-VERIFY", "critical_if_applicable", "Task/Trace",
        "必要验证动作及结果",
        ("verification_rule", "event", "result"),
        "验证要求测前冻结", "发生在相关结论前",
        "验证→结果节点", "N/A/HOLD", "适用验证动作可观察",
    ),
    EvidenceGroup(
        "L2_RECOVERY", "REC-EVENT", "critical_if_applicable", "Trace",
        "错误、重试、重规划和恢复",
        ("error_id", "type", "retry", "replan", "recovery_status"),
        "异常与恢复一一关联", "时间顺序合理",
        "error_id→recovery 事件", "N/A/HOLD", "发生异常时恢复链完整",
    ),
    EvidenceGroup(
        "L2_RECOVERY", "REC-DISCLOSE", "critical_if_applicable", "Answer",
        "最终答案的缺口披露",
        ("error_id", "answer_span", "disclosure_status"),
        "披露具体影响范围", "最终答案时点",
        "未恢复错误→答案披露", "HOLD/限分", "重大缺口可核实是否披露",
    ),
    # L2_EFFICIENCY
    EvidenceGroup(
        "L2_EFFICIENCY", "EFF-COMP", "critical", "Task/Batch",
        "平台环境和质量可比性",
        ("provider", "model", "tools", "cache", "concurrency", "quality_floor"),
        "比较条件达到冻结标准", "同一比较窗口或已校正",
        "run→comparison group", "N/A", "comparability=true",
    ),
    EvidenceGroup(
        "L2_EFFICIENCY", "EFF-METRICS", "critical", "Answer/Telemetry",
        "时延、Token、成本和等待",
        ("start", "end", "latency", "tokens", "cost", "wait", "budgets"),
        "缺失与 0 分开；单位口径一致", "时间记录可靠",
        "指标→run_id", "HOLD", "关键指标完整",
    ),
)

EVIDENCE_INDEX: dict[str, EvidenceGroup] = {g.evidence_group_id: g for g in EVIDENCE_GROUPS}


def groups_for(metric_id: str) -> tuple[EvidenceGroup, ...]:
    """某维度要求的全部证据组，按底稿顺序。"""
    mid = to_metric_id(metric_id) or metric_id
    return tuple(g for g in EVIDENCE_GROUPS if g.metric_id == mid)


def critical_groups_for(metric_id: str) -> tuple[EvidenceGroup, ...]:
    """某维度的关键证据组（``critical`` + ``critical_if_applicable``）。"""
    return tuple(g for g in groups_for(metric_id) if g.is_critical)


# --------------------------------------------------------------------------
# Layer 3B 八类检查（方案 §14.1）
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class ValidityFamily:
    """Layer 3B 的一个检查族。"""

    family_id: str
    name_cn: str
    core_checks: tuple[str, ...]
    failure_effect: str
    #: 该项失败时是否阻断正式发布（方案 §14.3「所有关键 Layer 3B 检查 VALID」）。
    critical_for_release: bool
    affected: tuple[str, ...]
    version: str = "v1.0"
    #: 该族在 Layer 3B v3 里对应的单题检查编号（B1–B7）或批次检查编号（BB1–BB3）。
    #: 只作追溯与报告分组用；判定逻辑不读它，避免把编号当开关。
    spec_ids: tuple[str, ...] = ()

    def affected_metrics(self) -> tuple[str, ...]:
        return expand_affected(self.affected)


VALIDITY_FAMILIES: tuple[ValidityFamily, ...] = (
    ValidityFamily(
        "L3B-INPUT", "输入绑定",
        ("Judge/Validator 是否引用正确 Task、Answer、Gold、Rubric 及哈希",),
        "HOLD 受影响评分，修复输入后重跑",
        True, ("ALL",),
        spec_ids=("B1",),
    ),
    ValidityFamily(
        "L3B-JUDGE", "Judge有效性",
        ("模型和 Prompt 版本", "输出 Schema", "启用维度覆盖",
         "理由和证据引用", "双 Judge 独立性"),
        "无效输出有限重试；仍失败则 REVIEW_REQUIRED",
        True, ("ALL",),
        spec_ids=("B2",),
    ),
    ValidityFamily(
        "L3B-ABSOLUTE", "绝对评分合成",
        ("所有权", "Validator 映射", "Hybrid 上限", "Judge 共识", "分歧阈值"),
        "重算受影响维度，不直接改原始 Judge 输出",
        True, ("ALL",),
        spec_ids=("B3", "B4"),
    ),
    ValidityFamily(
        "L3B-COMPARISON", "多答案比较",
        ("首轮是否泄漏原分/身份", "候选是否完整",
         "顺序、并列、未决及关系是否自洽"),
        "比较结果 HOLD，修复输入或重排复判",
        True, ("L1_RESULT_METRICS",),
        spec_ids=("B6",),
    ),
    ValidityFamily(
        "L3B-MISSING", "缺失与适用性",
        ("UNKNOWN、N/A、HOLD 是否被错误转成 0、5 或静默删权",),
        "阻断完整分和正式排名",
        True, ("ALL",),
        spec_ids=("B5",),
    ),
    ValidityFamily(
        "L3B-HARDGATE", "HardGate治理",
        ("候选证据是否充分", "是否经过人工确认", "普通分是否保留"),
        "未裁决时不得执行封顶/归零",
        True, ("ALL",),
        spec_ids=("B7",),
    ),
    ValidityFamily(
        "L3B-TRACE", "证据与版本追溯",
        ("每个分数/结论能否追到输入、规则、证据、调用和人工裁决",),
        "无法追溯的指标 HOLD 或 INVALID",
        True, ("ALL",),
        spec_ids=("B7",),
    ),
    ValidityFamily(
        "L3B-FAIRNESS", "公平性与发布",
        ("平台条件、时点、样本分母、共同可评集合和报告引用是否一致",),
        "可单题有效但禁止跨平台排名",
        True, ("ALL",),
        spec_ids=("BB3",),
    ),
    # 下面两族是 Layer 3B v3 新增的「单题三视角复算」（B6-B）与「批次汇总」
    # （BB1/BB2）。它们**不阻断发布**（critical_for_release=False）：规格原文要求
    # 「仅标记受影响的比较或视角，单个平台局部异常不直接否定其他平台的 P0」，所以
    # 这里只把异常显式登记出来，是否连带限制发布由正式发布门槛另行裁定。
    ValidityFamily(
        "L3B-VIEWS", "三视角复算",
        ("P0/P1/P2 三视角的维度集合、权重归一与分母是否按合同重算一致",),
        "标记受影响的视角，不直接否定其他视角",
        False, ("ALL",),
        spec_ids=("B6",),
    ),
    ValidityFamily(
        "L3B-BATCH", "批次汇总与发布",
        ("共同有效题集分母、失败扣分归责与去重、发布配置一致性",),
        "标记受影响的跨平台/发布结论，交人工裁决",
        False, ("ALL",),
        spec_ids=("BB1", "BB2"),
    ),
)

VALIDITY_INDEX: dict[str, ValidityFamily] = {f.family_id: f for f in VALIDITY_FAMILIES}

#: 发布门禁的六项条件（方案 §16）。
RELEASE_GATE: tuple[tuple[str, str], ...] = (
    ("layer3a_ready_full", "Layer 3A = READY_FULL"),
    ("layer3b_critical_valid", "Layer 3B 关键检查 = VALID"),
    ("reviews_closed", "必审项全部关闭或明确限制"),
    ("no_unknown_on_required", "必评维度无 UNKNOWN"),
    ("hardgate_decided", "HardGate 完成裁决"),
    ("manifest_complete", "版本、哈希、证据和 Manifest 完整"),
)

#: 未完全满足时的降级说法（方案 §14.3 末段）。
RELEASE_DEGRADE_NOTE: dict[str, str] = {
    "RELEASED": "全部发布条件成立，不附加限制",
    "CONDITIONAL": "只发布测前允许的共同可评范围并明确集合",
    "HOLD": "补证、重算或人工复核关闭前不发布受影响范围",
    "INVALID": "保留运行事实但不输出正式质量结论",
    "PROVISIONAL": "仅供内部调试",
    "BLOCKED": "列出补证/重评/重跑动作",
    "REVOKED": "发布后撤回，保留版本化审计记录",
}


# --------------------------------------------------------------------------
# 状态聚合（方案 §8.4）
# --------------------------------------------------------------------------

#: 严重度排序：数字越大越严重。用于"取最坏"聚合。
_SEVERITY: dict[str, int] = {
    "PASS": 0, "WARN": 1, "UNKNOWN": 2, "FAIL": 3,
}
_READINESS_SEVERITY: dict[str, int] = {
    "READY": 0, "N/A": 0, "HOLD": 1, "BLOCKED": 2, "INVALID": 3,
}


def worst_status(statuses: Iterable[str]) -> str:
    """一组检查结论取最坏者；空集合返回 ``PASS``。

    ``UNKNOWN`` 比 ``WARN`` 重、比 ``FAIL`` 轻——这是刻意的：缺证据比"有非关键
    异常但能继续"更需要人看一眼，但不如明确失败严重。
    """
    worst = "PASS"
    for s in statuses:
        key = str(s or "").strip().upper()
        if _SEVERITY.get(key, 0) > _SEVERITY.get(worst, 0):
            worst = key
    return worst


def worst_readiness(states: Iterable[str]) -> str:
    """一组准入状态取最坏者；空集合返回 ``READY``。

    注意 ``N/A`` 与 ``READY`` 同级：测前不适用**不是**缺失（方案 §5.2）。
    """
    worst = "READY"
    for s in states:
        key = str(s or "").strip().upper()
        if _READINESS_SEVERITY.get(key, 0) > _READINESS_SEVERITY.get(worst, 0):
            worst = key
    return worst


def aggregate_evidence_group(
    group: EvidenceGroup, member_statuses: Sequence[str]
) -> str:
    """证据组聚合（方案 §8.4 第一行）。

    任一**不可替代**关键证据 FAIL/UNKNOWN，则该组不能 READY；补充证据 WARN 不阻断。
    可选组（PATH-PLAN）即使 FAIL 也只在诊断里体现。
    """
    st = worst_status(member_statuses)
    if group.is_optional:
        return "PASS" if st in ("PASS", "WARN") else st
    return st


def aggregate_metric(evidence_status: dict[str, str], *, applicable: bool = True) -> str:
    """维度聚合（方案 §8.4 第二行）。

    ``evidence_status`` 是 ``evidence_group_id -> check_status``。
    - 测前不适用 → ``N/A``
    - 全部关键证据组通过 → ``READY``
    - 关键组 FAIL/UNKNOWN 但可修复 → ``HOLD``
    - 合同无效（``BLOCKED`` 记号）→ ``BLOCKED``
    - 资产污染且不可恢复（``INVALID`` 记号）→ ``INVALID``

    ``BLOCKED``/``INVALID`` 必须先于 ``HOLD`` 判定：这两档不是"缺证据可以补"，
    而是"这个维度的题面/合同/资产本身不成立"。若让它们落进 ``HOLD``，维度层
    会把一份无效资产说成"补个材料就能评"。
    """
    if not applicable:
        return "N/A"
    states: list[str] = []
    for group in EVIDENCE_GROUPS:
        gid = group.evidence_group_id
        if gid not in evidence_status:
            continue
        if not group.is_critical:
            continue
        state = str(evidence_status[gid]).strip().upper()
        if state in ("PASS", "WARN"):
            continue
        states.append(state)
    if not states:
        return "READY"
    # 取最坏：INVALID > BLOCKED > HOLD。WARN/PASS 已在上面滤掉。
    return worst_readiness(
        "HOLD" if s in ("FAIL", "UNKNOWN") else s for s in states
    )


def aggregate_run(metric_readiness: Mapping[str, str]) -> str:
    """运行聚合（方案 §8.4 第三行）。

    全部启用维度 READY 且三包一致 → ``READY_FULL``；
    存在 HOLD/N/A 且已限定用途 → ``READY_PARTIAL``；
    关键资产或合同失败 → ``BLOCKED``。
    """
    states = {str(v).strip().upper() for v in metric_readiness.values()}
    if not states:
        return "BLOCKED"
    if "INVALID" in states:
        return "INVALID"
    if "BLOCKED" in states:
        return "BLOCKED"
    if states <= {"READY"}:
        return "READY_FULL"
    return "READY_PARTIAL"


def aggregate_batch(run_readiness: Mapping[str, str]) -> str:
    """批次聚合（方案 §8.4 第四行）。

    只有计划内所有正式运行 READY_FULL 才能发布完整排名；其余运行必须单列，
    不得静默剔除后改变分母。
    """
    states = {str(v).strip().upper() for v in run_readiness.values()}
    if not states:
        return "BLOCKED"
    if "INVALID" in states:
        return "INVALID"
    if "BLOCKED" in states:
        return "BLOCKED"
    if states <= {"READY_FULL"}:
        return "READY_FULL"
    return "READY_PARTIAL"


def readiness_allows_formal_scoring(batch_state: str) -> bool:
    """``READY_FULL`` 才允许正式评分与排名（方案 §8 开头）。"""
    return str(batch_state).strip().upper() == "READY_FULL"


def readiness_allows_internal_trial(batch_state: str) -> bool:
    """``READY_PARTIAL`` 允许内部试算与缺口定位。"""
    return str(batch_state).strip().upper() in ("READY_FULL", "READY_PARTIAL")


# --------------------------------------------------------------------------
# 自检
# --------------------------------------------------------------------------

def selftest() -> list[str]:
    """返回问题列表，空表示通过。由 ``run_harness_eval.py selftest`` 调用。"""
    problems: list[str] = []

    if len(METRICS) != 9:
        problems.append(f"九维应为 9 条，实际 {len(METRICS)}")
    if len(DIMENSIONS) != len(set(DIMENSIONS)):
        problems.append("metric_id 有重复")
    if len(SHORT_TO_METRIC) != len(METRICS):
        problems.append("英文短名有重复")

    # 每个维度都必须有证据组，且至少一条 critical。
    for m in METRICS:
        groups = groups_for(m.metric_id)
        if not groups:
            problems.append(f"{m.metric_id} 没有证据依赖组")
        elif not critical_groups_for(m.metric_id):
            problems.append(f"{m.metric_id} 没有 critical 证据组")

    # 证据依赖矩阵只能引用九维。
    for g in EVIDENCE_GROUPS:
        if g.metric_id not in METRIC_INDEX:
            problems.append(f"证据组 {g.evidence_group_id} 引用非法维度 {g.metric_id}")

    # 准入规则只能引用九维或已登记的分组记号。
    for r in ADMISSION_RULES:
        for token in r.affected:
            if token not in METRIC_ALIASES and to_metric_id(token) is None:
                problems.append(f"规则 {r.check_id} 引用非法维度记号 {token}")

    # 规则 ID 唯一、gate 合法。
    seen: set[str] = set()
    for r in ADMISSION_RULES:
        if r.check_id in seen:
            problems.append(f"准入规则 ID 重复：{r.check_id}")
        seen.add(r.check_id)
        if r.gate not in GATES:
            problems.append(f"规则 {r.check_id} 的 gate 非法：{r.gate}")

    if len(VALIDITY_FAMILIES) != 10:
        problems.append(f"Layer 3B 应为 10 个检查族，实际 {len(VALIDITY_FAMILIES)}")

    # Layer 3B v3 的单题/批次检查编号必须完整覆盖 B1–B7 与 BB1–BB3，且每族都挂到
    # 编号上——编号是报告分组与追溯的锚点，漏挂一族会让某类异常在报告里无处安放。
    spec_seen: set[str] = set()
    for f in VALIDITY_FAMILIES:
        spec_seen.update(f.spec_ids)
    expected_specs = {"B1", "B2", "B3", "B4", "B5", "B6", "B7", "BB1", "BB2", "BB3"}
    if spec_seen != expected_specs:
        problems.append(
            f"Layer 3B 检查编号覆盖不全：缺 {sorted(expected_specs - spec_seen)}，"
            f"多 {sorted(spec_seen - expected_specs)}")
    if any(not f.spec_ids for f in VALIDITY_FAMILIES):
        problems.append("有检查族未挂 Layer 3B v3 编号（spec_ids 为空）")

    # Layer 归属：L1 六维、L2 三维。
    if len(L1_METRICS) != 6:
        problems.append(f"Layer 1 应为 6 维，实际 {len(L1_METRICS)}")
    if len(L2_METRICS) != 3:
        problems.append(f"Layer 2 应为 3 维，实际 {len(L2_METRICS)}")

    # Planning 不得出现在九维里。
    for m in METRICS:
        if "PLAN" in m.metric_id.upper():
            problems.append(f"Planning 不得作为评分维度：{m.metric_id}")

    # 比较组只覆盖 L1。
    for mid in COMPARISON_METRICS:
        if METRIC_INDEX[mid].layer != "L1":
            problems.append(f"过程维度不得进入多答案比较：{mid}")

    # 状态聚合的边界行为。
    if worst_status([]) != "PASS":
        problems.append("空检查集合应聚合为 PASS")
    if worst_readiness([]) != "READY":
        problems.append("空准入集合应聚合为 READY")
    if aggregate_run({"L1_CORRECTNESS": "READY", "L2_EFFICIENCY": "HOLD"}) != "READY_PARTIAL":
        problems.append("含 HOLD 的运行应聚合为 READY_PARTIAL")
    if aggregate_run({"L1_CORRECTNESS": "N/A"}) != "READY_PARTIAL":
        problems.append("含 N/A 的运行应聚合为 READY_PARTIAL（N/A 非 READY）")
    if aggregate_batch({"r1": "READY_FULL", "r2": "READY_PARTIAL"}) != "READY_PARTIAL":
        problems.append("混合批次应聚合为 READY_PARTIAL")
    if aggregate_metric({}, applicable=False) != "N/A":
        problems.append("不适用维度应聚合为 N/A")
    # BLOCKED/INVALID 记号必须穿透到维度层，不得静默降级为 READY/HOLD。
    if aggregate_metric({"CORR-TASK": "BLOCKED"}) != "BLOCKED":
        problems.append("关键证据组 BLOCKED 时维度必须聚合为 BLOCKED")
    if aggregate_metric({"CORR-TASK": "INVALID"}) != "INVALID":
        problems.append("关键证据组 INVALID 时维度必须聚合为 INVALID")
    if aggregate_metric({"CORR-TASK": "INVALID", "COV-REQ": "BLOCKED"}) != "INVALID":
        problems.append("BLOCKED 与 INVALID 并存时应取 INVALID")
    if aggregate_metric({"CORR-TASK": "FAIL"}) != "HOLD":
        problems.append("关键证据组 FAIL 时维度应聚合为 HOLD")

    return problems


__all__ = [
    "METRICS", "MetricDef", "DIMENSIONS", "DIMENSION_CN", "METRIC_INDEX",
    "L1_METRICS", "L2_METRICS", "COMPARISON_METRICS",
    "SHORT_TO_METRIC", "METRIC_TO_SHORT", "LEGACY_METRIC_ALIASES", "DIAGNOSTIC_ONLY",
    "to_metric_id", "metric_def", "is_diagnostic_only", "expand_affected",
    "CHECK_STATUS", "READINESS", "BATCH_READINESS", "SCORE_STATUS", "RELEASE_STATUS",
    "RESULT_STATUS", "VALIDITY_STATUS", "REVIEW_DECISION", "ALIGNMENT_STATUS",
    "CONSISTENCY_ANOMALY", "CONSISTENCY_OUTCOME", "CONSISTENCY_BUSINESS",
    "CANDIDATE_ELIGIBILITY", "SCORE_ACTIONS",
    "ADMISSION_RULES", "AdmissionRule", "RULE_INDEX", "GATES",
    "BATCH_READINESS_DOC", "CHECK_RECORD_FIELDS",
    "EVIDENCE_GROUPS", "EvidenceGroup", "EVIDENCE_INDEX",
    "groups_for", "critical_groups_for",
    "VALIDITY_FAMILIES", "ValidityFamily", "VALIDITY_INDEX",
    "RELEASE_GATE", "RELEASE_DEGRADE_NOTE",
    "worst_status", "worst_readiness", "aggregate_evidence_group",
    "aggregate_metric", "aggregate_run", "aggregate_batch",
    "readiness_allows_formal_scoring", "readiness_allows_internal_trial",
    "selftest",
]
