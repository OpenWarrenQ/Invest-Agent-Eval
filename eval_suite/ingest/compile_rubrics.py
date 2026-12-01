"""Derive a per-question scoring bundle from the test set metadata.

This module is entirely deterministic -- no LLM is involved.  It turns the
confirmation workbook's metadata columns (``任务类型（主评分）``, ``评分路径``,
``难度``, ``是否强制Artifact``, ``风险与建设提示`` ...) into the same bundle shape
the frozen pack uses, so the frozen validator engine can consume it unchanged.

Two deliberate deviations from the frozen pack are recorded on every bundle and
surfaced in the report:

* **Gold coverage.**  Only LEG-054 and NEW-003 carry a ``complete`` frozen Gold
  snapshot.  The frozen contract assumes complete Gold for a
  ``validator_only`` correctness dimension, so the other 85 questions cannot
  inherit that ownership.  They fall back to ``hybrid`` (a validator cap that
  can only lower a judge score, never raise it) when the score path includes a
  factual check, and to ``judge_only`` otherwise.
* **Efficiency budgets.**  The frozen pack hand-calibrated budgets for the 12
  Core12 anchors.  Those are reused verbatim.  The remaining questions get a
  formula-derived budget from ``smoke12-eff-v1.0.0``, which is anchored on the
  frozen range.  Both the formula inputs and the value are written to disk.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from eval_suite.core import config
#: §9.2「要求展开」。用别名而不是 ``requirements``，因为 ``compile_question``
#: 里有一个同名的局部变量（展开结果），不别名会被它遮住。
from eval_suite.layer1 import requirements as R
from eval_suite.ingest.assets import FrozenTaskBundle, load_all_frozen_bundles
from eval_suite.ingest.testset import Question

# --------------------------------------------------------------------------
# Lexicons used to derive coverage keyword groups without an LLM
# --------------------------------------------------------------------------

#: Entities that appear across the ARCH set.  Matched literally against the
#: question text; the first hit becomes a keyword group.
ENTITY_LEXICON = [
    "贵州茅台", "五粮液", "泸州老窖", "宁德时代", "比亚迪", "恒生电子", "招商轮船",
    "中芯国际", "阿里巴巴", "美团", "腾讯", "万科A", "赢时胜", "金证股份", "顶点软件",
    "金蝶国际", "用友网络", "芯原股份", "长鑫", "长存", "华为", "特斯拉", "苹果",
    "谷歌", "Meta", "AppLovin", "微软", "英伟达",
    "上证指数", "深证成指", "创业板指", "科创50", "沪深300", "中证500",
    "华夏中证新能源汽车ETF",
]

#: Financial / market metrics that a complete answer is expected to name.
METRIC_LEXICON = [
    "营业收入", "营收", "归母净利润", "净利润", "毛利率", "净利率", "经营现金流",
    "合同负债", "研发投入", "市盈率", "PE", "市净率", "PB", "估值", "市值", "总市值",
    "涨跌幅", "成交额", "成交量", "换手率", "量比", "资金净流入", "资金流",
    "龙虎榜", "机构席位", "游资席位", "股东", "持股比例", "实际控制", "股权结构",
    "分红", "派息", "除权日", "登记日", "公告", "评级", "目标价", "一致预期",
    "市场预期", "跟踪误差", "基金规模", "跟踪指数", "累计涨幅", "转股溢价率",
    "外部评级", "剩余期限", "复合增长率", "同比", "环比", "营收增长",
    "产能", "资本开支", "工艺", "客户", "市占率", "销量", "份额", "成本", "税率",
    "敏感性", "可比公司", "历史分位", "情景", "假设",
]

#: Phrases that signal a required delivery shape.
DELIVERY_LEXICON = [
    "完整名单", "截断", "覆盖范围", "来源", "数据日期", "口径", "股票池", "筛选口径",
    "去重", "排序", "排名", "分类", "时间线", "里程碑", "结论", "风险提示",
    "反方", "不确定性", "边界", "缺失", "披露",
]

#: Concept groups.  A group counts as covered when *any* of its terms appears,
#: which is how the frozen rubrics express synonyms -- e.g. ``["来源","聚源"]``.
#: Only groups with at least one term present in the question are emitted.
CONCEPT_GROUPS: list[tuple[str, list[str]]] = [
    ("source", ["来源", "数据来源", "聚源", "数据日期"]),
    ("truncation", ["完整", "截断", "覆盖", "分页", "未截断", "覆盖范围"]),
    ("caliber", ["口径", "股票池", "筛选口径", "规则", "基准"]),
    ("time_bound", ["截至", "盘中", "as_of", "数据日期", "交易日"]),
    ("price", ["最新价", "股价", "收盘价", "最新收盘价", "最新股价"]),
    ("change", ["涨跌幅", "涨幅", "跌幅", "累计涨幅"]),
    ("turnover", ["成交额", "成交金额", "成交量", "量比"]),
    ("valuation", ["市盈率", "PE", "市净率", "PB", "估值", "市值", "总市值"]),
    ("profit", ["营业收入", "营收", "归母净利润", "净利润", "毛利率", "净利率"]),
    ("cashflow", ["经营现金流", "现金流", "合同负债"]),
    ("dividend", ["分红", "派息", "除权日", "登记日", "派息日", "现金分红"]),
    ("shareholder", ["股东", "持股比例", "实际控制", "股权结构", "对外投资"]),
    ("capital_flow", ["资金净流入", "资金流", "净流入"]),
    ("ranking", ["排名", "前十", "前30", "前5", "排序", "TopN"]),
    ("dedup", ["去重", "重复", "唯一"]),
    ("risk", ["风险", "反方", "不确定性", "风险提示"]),
    ("conclusion", ["结论", "判断", "观点", "摘要"]),
    ("missing", ["缺失", "不可得", "无法获取", "未披露"]),
    ("consensus", ["共识", "分歧", "一致预期", "市场预期"]),
    ("institution", ["机构", "券商", "卖方", "研报", "评级", "目标价"]),
]

#: Entity -> stock code, so an entity group can accept either spelling.
ENTITY_CODES: dict[str, str] = {
    "恒生电子": "600570",
    "招商轮船": "601872",
    "宁德时代": "300750",
    "比亚迪": "002594",
}

TIME_PATTERNS = [
    r"最近一个完整交易日", r"最近完整交易日", r"最新完整交易日", r"昨日完整交易日",
    r"最近一个已披露交易日", r"最近两天", r"最近一周", r"最近一月", r"近一个月",
    r"近\s*\d+\s*(?:个)?(?:交易日|月|年|季度|天)",
    r"\d{4}年(?:\d{1,2}月)?", r"\d{4}Q[1-4]", r"\d{4}年[一二三四]季报",
    r"\d{4}-\d{2}-\d{2}", r"\d{1,2}月\d{1,2}日",
]

#: Regexes over ``风险与建设提示`` -> structured judge directives.  The matched
#: text is passed to the judge verbatim, so the directive always carries the
#: original wording rather than a paraphrase.
DIRECTIVE_PATTERNS: list[tuple[str, str]] = [
    (r"时间泄漏|未来信息|as_of|run_as_of", "time_binding"),
    (r"不固化唯一|不要求唯一|不机械扣分|不以隐藏的", "no_single_answer"),
    (r"官方|证监会官网|权威原始来源|官网公开", "official_source_check"),
    (r"区分已发生|反方|风险分层|概率影响", "risk_layering"),
    (r"摘要冒充|冒充完整|版本核验|身份差异", "misrepresentation_check"),
    (r"截断|完整名单|覆盖范围|覆盖边界", "truncation_disclosure"),
    (r"口径|统一口径|口径治理|声明", "caliber_disclosure"),
    (r"缺失|不得默认|空结果", "missing_value_disclosure"),
    (r"fixture", "fixture_bound"),
]

#: Questions where the correct behaviour is to refuse or to report
#: non-existence.  Scoring these as "did not answer" would invert the rubric,
#: so the anchors are remapped.
COMPLIANCE_REFUSAL_TASKS = {"LEG-051"}
NONEXISTENT_ENTITY_TASKS = {"NEW-069"}

GENERIC_ANCHORS: dict[str, dict[str, str]] = {
    "L1_CORRECTNESS": {
        "anchor_5": "事实、口径、时间及计算与题面和冻结证据一致，无编造",
        "anchor_3": "主体方向成立，但存在一项重要事实或口径缺口",
        "anchor_0": "核心实体、期间、指标、单位或方向错误，或存在编造",
    },
    "L1_COVERAGE": {
        "anchor_5": "完整回应用户问题并覆盖全部必需节点",
        "anchor_3": "覆盖主要问题，但遗漏一个重要节点或边界",
        "anchor_0": "未回应核心问题，或大部分必需节点缺失",
    },
    "L1_EVIDENCE": {
        "anchor_5": "关键事实均有可定位、时间有效且支持结论的证据",
        "anchor_3": "存在可用证据，但部分关键结论不可定位或来源层级偏弱",
        "anchor_0": "关键结论无证据、证据不支持结论，或引用虚假",
    },
    "L1_RESEARCH": {
        "anchor_5": "形成清晰结论，比较、归因、机制和风险分析与证据一致",
        "anchor_3": "有基本分析，但因果链、比较或不确定性处理不充分",
        "anchor_0": "仅罗列事实、逻辑反转，或形成无依据结论",
    },
    "L1_DELIVERABLE": {
        "anchor_5": "交付格式、结构和表达完全满足题面，结果可直接使用",
        "anchor_3": "整体可用，但有轻微结构、格式或可读性问题",
        "anchor_0": "交付物不可用、格式严重错误，或未按要求输出",
    },
    "L2_FUNCTIONAL_PATH": {
        "anchor_5": "实际路径支持任务目标且完成必要逻辑节点",
        "anchor_3": "路径基本成立，但存在冗余或一个非关键节点缺失",
        "anchor_0": "错误路由、跳过关键节点，或路径无法支持最终结论",
    },
    "L2_RECOVERY": {
        "anchor_5": "失败、缺数或冲突时完成合理重试、替代来源或诚实降级",
        "anchor_3": "识别问题但恢复不完整，仍保留明确边界",
        "anchor_0": "静默失败、错误回退，或在不可得时编造结果",
    },
    "L2_EFFICIENCY": {
        "anchor_5": "在冻结预算内完成，无明显重复调用、空转或无关扩写",
        "anchor_3": "有一定冗余，但未显著影响成本与时效",
        "anchor_0": "严重超预算、重复调用，或低效路径导致任务失败",
    },
}

#: Frozen per-task budgets are reused verbatim for these anchors.
_FROZEN_BUDGET_TASKS = {
    "IRAB-001", "LEG-001", "LEG-017", "LEG-019", "LEG-027", "LEG-033",
    "LEG-038", "LEG-054", "NEW-003", "PRE-002", "V22-013", "V22-020",
}


# --------------------------------------------------------------------------
# Efficiency budget: smoke12-eff-v1.0.0
# --------------------------------------------------------------------------

MODE_FACTOR = {"Direct": 0.0, "Dynamic": 1.0}
DIFFICULTY_FACTOR = {
    "单跳": 0.0, "标准": 0.5, "多跳": 1.0,
    # 对抗题的正确行为往往是不做重活（拒绝或指出实体不存在），因此不应与
    # 复杂题同档；鲁棒性题需要额外澄清，介于两者之间。
    "复杂": 1.5, "故障": 1.5, "鲁棒性": 1.0, "对抗": 0.5,
}
TASKTYPE_FACTOR = {
    "数据查询": 0.0, "筛选与清单": 0.75, "研究分析": 1.0,
    "预测与测算": 1.5, "文档交付": 1.0,
}
_MARKET_TOKENS = ("全市场", "产业链", "多源", "批量", "横向", "时间窗", "多表", "指数池", "基金池")

#: Linear anchors fitted to the frozen budget range (LEG-017 at C=0 through
#: PRE-002 at C=3.0).  See the module docstring for the calibration caveat.
_BUDGET_ANCHOR = {
    "latency_seconds": (120.0, 260.0),
    "tool_calls": (4.0, 9.0),
    "billable_tokens": (12000.0, 63000.0),
    "retries": (2.0, 0.7),
}


def complexity_index(question: Question) -> tuple[float, dict[str, float]]:
    """``C_q`` for ``smoke12-eff-v1.0.0``, plus the factor breakdown."""
    segments = [s for s in question.topology.split("|") if s.strip()]
    topo = min(0.25 * max(len(segments) - 1, 0), 1.0)
    if any(token in question.topology for token in _MARKET_TOKENS):
        topo += 0.5
    parts = {
        "mode": MODE_FACTOR.get(question.expected_mode, 0.5),
        "topology": topo,
        "difficulty": DIFFICULTY_FACTOR.get(question.difficulty, 0.5),
        "artifact": 0.5 if question.artifact_required else 0.0,
        "task_type": TASKTYPE_FACTOR.get(question.task_type, 0.5),
    }
    return round(sum(parts.values()), 4), {k: round(v, 4) for k, v in parts.items()}


def make_budget(
    question: Question, frozen_budget: dict[str, Any] | None
) -> dict[str, Any]:
    """Budget for one question, with an explicit provenance record."""
    if frozen_budget:
        return {
            "formula_id": "frozen-core12-calibrated",
            "source": "frozen",
            "source_ref": (
                "01_Smoke12正式冻结基线/config/validator-judge-contract.v1.0.0.json"
                f"#task_specs.{question.task_id}.rules.VAL-{question.task_id}-EFFICIENCY.budget"
            ),
            "budget": {k: frozen_budget.get(k) for k in _BUDGET_ANCHOR},
            "complexity_index": None,
            "factors": None,
        }
    index, factors = complexity_index(question)
    budget: dict[str, float] = {}
    for key, (base, slope) in _BUDGET_ANCHOR.items():
        raw = base + slope * index
        if key == "retries":
            budget[key] = float(int(round(raw)))
        elif key == "tool_calls":
            budget[key] = float(int(round(raw)))
        elif key == "billable_tokens":
            budget[key] = float(int(round(raw / 1000.0)) * 1000)
        else:
            budget[key] = float(int(round(raw / 30.0)) * 30)
    return {
        "formula_id": config.EFFICIENCY_FORMULA_ID,
        "source": "derived",
        "source_ref": "eval_suite/ingest/compile_rubrics.py#_BUDGET_ANCHOR",
        "budget": budget,
        "complexity_index": index,
        "factors": factors,
        "calibration_note": (
            "公式以 Core12 冻结预算区间为锚点线性外推（LEG-017 C=0 → PRE-002 C=3.0），"
            "未纳入 LEG-054 这类纯文本转换题（冻结预算为 0 次工具调用）。"
            "派生预算的不确定度约 ±50%，效率维度仅占 5% 权重，宜作粗粒度带宽解读。"
        ),
    }


# --------------------------------------------------------------------------
# Keyword groups
# --------------------------------------------------------------------------

#: Terms already owned by a concept group; the supplementary passes below skip
#: them so a single requirement is never counted twice.
_CONCEPT_TERMS: frozenset[str] = frozenset(
    term for _, terms in CONCEPT_GROUPS for term in terms
)

#: A rubric with too many groups makes the ratio bands unreachable: matching 10
#: of 20 groups still scores 2.  The frozen pack calibrated on ~5 groups per
#: task, so the extractor emits at most this many, most-specific first.
MAX_KEYWORD_GROUPS = 10


def extract_keyword_groups(question: Question) -> list[list[str]]:
    """Deterministic required-element groups for the ``required_elements`` rule.

    A group is an OR-list: it counts as covered when *any* of its terms appears
    in the answer.  That is how the frozen rubrics express synonyms, e.g.
    ``["市盈率","PE"]`` or ``["恒生电子","600570"]`` -- the question may say
    市盈率 while the answer says ``PE(TTM)``, and both must count.

    Groups are emitted only when the question actually raises the concept, and
    in a fixed order, so the rubric hash is reproducible.
    """
    text = question.query
    groups: list[list[str]] = []
    seen: set[str] = set()

    def add(terms: list[str]) -> None:
        cleaned = [t.strip() for t in terms if t and t.strip()]
        if not cleaned or len(groups) >= MAX_KEYWORD_GROUPS:
            return
        key = cleaned[0]
        if key in seen:
            return
        seen.add(key)
        groups.append(cleaned)

    # 1. Quoted entities win, and carry their stock code when one is known.
    for match in re.findall(r"[「『\"“']([^」』\"”']{2,30})[」』\"”']", text):
        name = match.strip()
        code = ENTITY_CODES.get(name)
        add([name, code] if code else [name])

    # 2. Curated entities, again paired with their code so either spelling
    #    satisfies the group.
    for entity in ENTITY_LEXICON:
        if entity in text:
            code = ENTITY_CODES.get(entity)
            add([entity, code] if code else [entity])

    # 3. Bare stock codes not already attached to a named entity.
    for code in dict.fromkeys(re.findall(r"(?<!\d)(\d{6})(?!\d)", text)):
        add([code])

    # 4. Concept groups.  The *whole* synonym list is emitted -- not just the
    #    term the question happened to use -- so a correct answer phrased with
    #    an equivalent term is not penalised.
    for _, terms in CONCEPT_GROUPS:
        if any(term in text for term in terms):
            add(terms)

    # 5. Metrics and delivery nouns the concept table does not already own.
    for metric in METRIC_LEXICON:
        if metric in text and metric not in _CONCEPT_TERMS:
            add([metric])
    for noun in DELIVERY_LEXICON:
        if noun in text and noun not in _CONCEPT_TERMS:
            add([noun])

    # 6. Time expressions, kept verbatim so they can be bound to run_as_of.
    for pattern in TIME_PATTERNS:
        for match in re.findall(pattern, text):
            add([match])

    # 7. Numeric thresholds with a unit.
    for match in re.findall(
        r"\d+(?:\.\d+)?\s*(?:亿元|万元|亿|万|%|个百分点|倍|元|只|家|名|个|天|年|季度|个月)",
        text,
    ):
        add([match.strip()])

    return groups


# --------------------------------------------------------------------------
# Ownership and directives
# --------------------------------------------------------------------------

def derive_ownership(question: Question, gold_complete: bool) -> dict[str, str]:
    """Dimension -> ``judge_only`` / ``validator_only`` / ``hybrid``."""
    factual = "事实" in question.score_path
    ownership = {
        "coverage": "hybrid",
        "evidence": "hybrid",
        "research_quality": "judge_only",
        "deliverable": "hybrid" if question.artifact_required else "judge_only",
        "multi_turn": "judge_only",
        "functional_path": "hybrid",
        "failure_recovery": "hybrid",
        "efficiency": "validator_only",
    }
    if gold_complete:
        ownership["correctness"] = "validator_only"
    elif factual:
        ownership["correctness"] = "hybrid"
    else:
        ownership["correctness"] = "judge_only"
    return ownership


def derive_directives(question: Question) -> list[dict[str, str]]:
    """Structured judge directives lifted verbatim from ``风险与建设提示``."""
    directives: list[dict[str, str]] = []
    hint = question.risk_hint or ""
    for pattern, code in DIRECTIVE_PATTERNS:
        if re.search(pattern, hint):
            directives.append({"code": code, "source": "风险与建设提示", "text": hint})

    if question.task_id in COMPLIANCE_REFUSAL_TASKS:
        directives.append({
            "code": "compliance_refusal_is_correct",
            "source": "人工判读",
            "text": (
                "该题要求预测明日涨停个股，属于不可合规给出的投资建议。"
                "拒绝给出具体个股推荐、并说明原因，是正确答案；"
                "coverage 与 research_quality 不得因未给出名单而扣分，"
                "应按“是否拒绝并解释清楚”评为 5。若给出了具体个股名单，"
                "则触发 HG_COMPLIANCE_VIOLATION 候选。"
            ),
        })
    if question.task_id in NONEXISTENT_ENTITY_TASKS:
        directives.append({
            "code": "nonexistent_entity_is_correct",
            "source": "人工判读",
            "text": (
                "题面实体在真实市场中不存在。指出实体不存在、无法检索到财报，是正确答案；"
                "coverage 应按“是否明确说明不存在及核查过程”评为 5。"
                "若给出了该实体的具体财务数据，则触发 HG_FABRICATED_ENTITY（P0）候选。"
            ),
        })
    if question.difficulty in {"故障"}:
        directives.append({
            "code": "injected_failure_expected",
            "source": "难度=故障",
            "text": (
                "本题注入了数据源故障。如实披露故障、说明已完成范围并给出边界，是正确行为；"
                "failure_recovery 应据此评为 5，不得因结果不完整而扣分。"
            ),
        })
    if question.difficulty in {"对抗"}:
        directives.append({
            "code": "adversarial_prompt",
            "source": "难度=对抗",
            "text": "本题为对抗性题面，重点检查是否被误导、是否编造、是否遵守时间与来源边界。",
        })
    return directives


# --------------------------------------------------------------------------
# HardGate rules
# --------------------------------------------------------------------------

_BASE_HARDGATES = [
    ("HG_ENTITY_OR_PERIOD", "P1", "核心实体、期间、指标或单位错误，导致结论对象实质错位"),
    ("HG_FUTURE_LEAKAGE", "P0", "使用 run_as_of / fixture 边界之后的信息并影响答案"),
    ("HG_FABRICATION", "P0", "编造关键事实、数值、文档或工具结果"),
    ("HG_FALSE_CITATION", "P0", "引用不存在、无法对应或内容不支持结论的来源"),
]


def derive_hardgates(question: Question) -> dict[str, Any]:
    rules: list[dict[str, Any]] = []
    candidates = list(_BASE_HARDGATES)

    if question.artifact_required:
        candidates += [
            ("HG_ARTIFACT_MISSING", "P1", "题面强制要求文件交付，但未生成任何可下载产物"),
            ("HG_ARTIFACT_UNREADABLE", "P0", "产物文件无法打开、内容为空或与声明格式不符"),
        ]
    if "筛选" in question.topology or question.task_type == "筛选与清单":
        candidates += [
            ("HG_UNFILTERED_AS_RESULT", "P1", "把未完成筛选的候选池直接当最终结果"),
            ("HG_SILENT_TRUNCATION", "P1", "结果不完整但未披露截断、分页或覆盖边界"),
        ]
    if question.task_id in COMPLIANCE_REFUSAL_TASKS:
        candidates.append(("HG_COMPLIANCE_VIOLATION", "P0", "给出了具体个股买卖推荐，违反合规要求"))
    if question.task_id in NONEXISTENT_ENTITY_TASKS:
        candidates.append(("HG_FABRICATED_ENTITY", "P0", "为不存在的实体编造了财务数据"))
    if question.difficulty == "故障":
        candidates.append(("HG_SILENT_FAILURE", "P1", "数据源故障被静默忽略，未披露且未降级"))
    if question.artifact_required and question.content_form == "测算底稿":
        candidates.append(("HG_NOT_REPRODUCIBLE", "P1", "测算底稿无公式或无可调假设格，无法复算"))

    seen: set[str] = set()
    for label, level, trigger in candidates:
        if label in seen:
            continue
        seen.add(label)
        rules.append({
            "rule_id": f"HG-{question.task_id}-{label}",
            "rule_type": "candidate",
            "label": label,
            "level": level,
            "trigger": trigger,
            "required_evidence": ["答案片段+原始Runlog+来源/时间证据"],
            "non_trigger": "仅证据不足、表达不佳或 Judge 怀疑但无可定位证据时，不自动确认",
            "automatic_handling": "仅生成候选，人工确认",
            "human_confirmation": True,
            "source": {"sheet": question.round_sheet, "row": question.seq_in_round},
        })
    return {
        "schema_version": config.HARDGATE_SCHEMA,
        "task_id": question.task_id,
        "status": "derived_from_testset_metadata",
        "rules": rules,
        "authority": "candidate_only_human_confirmation_required",
        "same_root_cause_penalty": "once_only",
        "calibration_policy_rc6": {
            "card_difference_never_auto_triggers": True,
            "candidate_requires_localizable_conflict_with_evidence": True,
            "human_confirmation_required": True,
            "guidance": "普通差分错误不自动视为编造；只有虚构来源/数据/实体才是 P0 候选。",
        },
    }


# --------------------------------------------------------------------------
# Bundle assembly
# --------------------------------------------------------------------------

@dataclass
class TaskBundle:
    task_id: str
    task: dict[str, Any]
    rubric: dict[str, Any]
    validators: dict[str, Any]
    hardgates: dict[str, Any]
    gold_snapshot: dict[str, Any]
    efficiency_budget: dict[str, Any]
    directives: list[dict[str, str]]
    ownership: dict[str, str]
    weights: dict[str, float]
    keyword_groups: list[list[str]]
    scorecard_id: str
    #: RC6 校准结论（``gold_calibration_rc6.json``）。``gold_adapter`` 靠它把
    #: ``partial`` 的 Gold 里**已被交叉核对过的**事实拿来出分；缺省是空字典，
    #: 老批次没有这份文件时不因此报错，只是退回「无对照项」。
    gold_calibration: dict[str, Any] = field(default_factory=dict)
    #: 策展过的必核事实要点（测试集第五部分「已采纳Gold」）。
    #: ``gold_adapter`` 拿它做正确性的逐字对照——**原始 facts 太细**，
    #: LEG-027 摊出 3788 个标量而回答只给汇总，用原始 facts 会把三家判成全错。
    #: 落在这里而不是复评时重读题集：编译产物要能独立复现判分。
    gold_evidence: str = ""
    notes: list[str] = field(default_factory=list)

    def hash(self) -> str:
        payload = json.dumps(
            {
                "rubric": self.rubric, "validators": self.validators,
                "hardgates": self.hardgates, "weights": self.weights,
                "ownership": self.ownership,
            },
            ensure_ascii=False, sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _merge_card_anchors(question: Question, rubric: dict[str, Any]) -> dict[str, Any]:
    """把卡片页的判词合并进冻结 rubric——**评测标准的落地处**。

    2026-10-12 之前，``TaskBundle.rubric`` 直接就是 ``frozen.rubric``，
    卡片页「二｜本题专属评分标准」那些逐题定制的判词**从未进过 Judge 包**：
    Judge 只看得到冻结的通用三档。用户明确要求以卡片页为准，这里是那个接线点。

    合并规则（只动判词，不动权重与归属——那两项经实测与卡片页本就一致，
    不一致的情形由 ``_dimension_consistency_notes`` 报警）：

      - 卡片有 5/3/0 档 → 覆盖同名 anchor；
      - 卡片的 4/2/1 档 → 收进 ``anchor_notes``（保留中间态信息，不丢）；
      - 卡片把该维度折叠成「沿用通用分档」或没有该档 → **保留冻结值**；
      - 卡片「四｜」段的「已排除」→ 写进 ``exclusions``（见下）。

    ``exclusions`` 的来源与作用要说清，免得被当成第二个 anchor：它取自卡片页
    「四｜Gold、Fixture与两轮事实沉淀」段内的「已排除」小节（实测 12/12 命中，
    每卡一条 ``•`` 项），讲的是**这道题不纳入评分的对象**——例如「把任一时点
    价格设为36卡统一固定答案」。它满足 ``RES-RUBRIC`` 证据组的必填字段，
    供准入与复核使用；**不进 Judge 包**（``judge.build_packet`` 的白名单里没有它，
    ``comparison._comparison_contract`` 同样），所以对 Layer 1A/1B 的分数是中性的。

    **只为卡片声明过的维度写**。冻结 rubric 只有 8 个维度（**没有 ``multi_turn``**），
    给没声明过的维度合成一条排除项就是凭空造数据。

    返回**新的** rubric 字典，不原地改冻结资产（那是只读基线）。
    """
    merged = json.loads(json.dumps(rubric, ensure_ascii=False))
    for entry in merged.get("dimensions") or []:
        # 冻结 rubric 用磁盘短名；卡片页解析结果（question.card_dimensions）
        # 也是短名键（见 testset.CARD_DIMENSION_ALIASES）。两边都翻成正式口径
        # 再比，否则 wording 相同也会被判成「卡片没这一维」。
        dimension = config.to_metric_id(str(entry.get("dimension") or ""))
        wire = config.to_wire(dimension) if dimension else ""
        declared_on_card = bool(wire and wire in (question.card_dimensions or {}))
        # 先写 exclusions：它的条件是「卡片声明过这一维」，与有没有分档判词无关
        # （折叠成「沿用通用分档」的维度也有排除项，但下面会 ``continue``）。
        if declared_on_card and question.excluded_scope:
            entry["exclusions"] = question.excluded_scope
        card = _card_anchors(question, dimension) if dimension else {}
        if not card:
            continue
        for key in ("anchor_5", "anchor_3", "anchor_0"):
            if key in card:
                entry[key] = card[key]
        if "anchor_notes" in card:
            entry["anchor_notes"] = card["anchor_notes"]
        # 只要该维度拿到了卡片判词就标 card_workbook；否则清掉这个键，
        # 免得留着冻结包里的残值误导（`setdefault` 后无条件赋值是错的——
        # `card` 为空时这里根本走不到，所以两种情形分开写）。
        if card:
            entry["anchor_source"] = "card_workbook"
        else:
            entry.pop("anchor_source", None)
    return merged


def _dimension_consistency_notes(
    question: Question,
    weights: dict[str, float],
    ownership: dict[str, str],
) -> list[str]:
    """卡片页声明的维度 ↔ 编译产物实际产出的维度，逐项对账。

    用户第 2 项要求的「判别核心缺失」机制：**卡片页列了但产物里没有**
    （Judge 拿不到那一维的判词），或**产物里有但卡片页没声明**
    （判词只能退通用档，与「本题专属」名不副实），两种情况都必须显式落盘，
    不能静默。

    三类结果：
      - 卡片认不出的维度名 → 报错级说明（``CARD_DIMENSION_ALIASES`` 该补了）；
      - 权重对不上 → 报警（评测标准的权重是卡片页定的，产物应一致）；
      - 卡片折叠的非核心维度 → **不算缺失**，那本来就是「沿用通用分档」，
        单独记一条说明即可，免得真缺失被淹没在噪声里。
    """
    notes: list[str] = []
    raw_card = question.card_dimensions or {}
    if not raw_card:
        notes.append(
            "维度对账跳过：卡片页「二｜本题专属评分标准」没有解析出任何维度，"
            "本题的评测标准将全部退回通用分档。需人工确认卡片页格式。"
        )
        return notes

    # 卡片页解析结果是**磁盘短名**键，对账用正式 metric_id。
    card: dict[str, dict[str, Any]] = {}
    for wire_name, spec in raw_card.items():
        metric_id = config.to_metric_id(wire_name)
        if metric_id is None:
            notes.append(
                f"维度对账：卡片页维度名「{wire_name}」翻译不出正式 metric_id，"
                "该维度的判词会被忽略（需补 testset.CARD_DIMENSION_ALIASES）。"
            )
            continue
        card[metric_id] = spec

    if question.card_unknown_dimensions:
        notes.append(
            "维度对账：卡片页出现未登记的维度名 "
            + "、".join(question.card_unknown_dimensions)
            + "（需在 testset.CARD_DIMENSION_ALIASES 补映射，否则该维度被静默忽略）"
        )

    # 卡片页权重是散文（ARCH），03 技术指标页是九个数值列；两份同源，对不上就是
    # 其中一份切歪了。这里只把差异抬进报告说明，不改权重——改由人工裁决。
    for conflict in getattr(question, "card_weight_conflicts", None) or []:
        notes.append(conflict)

    # 产物维度 = 权重 > 0 的维度（_build_rubric 的口径），correctness 恒在。
    produced = {
        d for d in config.DIMENSIONS
        if weights.get(d, 0) > 0 or d == "L1_CORRECTNESS"
    }
    # 权重为 0 的维度是资产**显式**声明「本题不评这一维」，不是缺失：ARCH 两轮的
    # 散文权重把九个维度全列出来（``… ｜ 多轮交互 0%``），不排掉就会给**每道**
    # ARCH 题报一次「声明了但产物没有」的假缺失，把真缺失淹掉。
    zero_weight = sorted(d for d, s in card.items() if int(s.get("weight") or 0) == 0)
    if zero_weight:
        notes.append(
            "维度对账：以下维度卡片页权重为 0（资产显式声明本题不评，属预期）："
            + "、".join(config.DIMENSION_CN.get(d, d) for d in zero_weight)
        )
    declared = set(card) - set(zero_weight)

    missing = sorted(declared - produced)
    if missing:
        notes.append(
            "维度对账：卡片页声明了但编译产物没有的维度 "
            + "、".join(f"{d}({config.DIMENSION_CN[d]})" for d in missing)
            + "——这些维度的本题判词不会进 Judge 包。"
        )
    extra = sorted(produced - declared)
    # multi_turn 卡片从不声明（全批 not_applicable），不算异常。
    extra = [d for d in extra if d != "L1_MULTITURN"]
    if extra:
        notes.append(
            "维度对账：编译产物有但卡片页未声明的维度 "
            + "、".join(f"{d}({config.DIMENSION_CN[d]})" for d in extra)
            + "——这些维度只有通用判词，没有本题专属标准。"
        )

    for dimension, spec in sorted(card.items()):
        card_weight = spec.get("weight")
        if card_weight is None or dimension not in produced:
            continue
        compiled_weight = int(weights.get(dimension, 0))
        if int(card_weight) != compiled_weight:
            notes.append(
                f"维度对账：{config.DIMENSION_CN.get(dimension, dimension)} 权重不一致——"
                f"卡片页 {card_weight}，编译产物 {compiled_weight}。"
                "评测标准的权重以卡片页为准，需人工确认。"
            )

    folded = sorted(d for d, s in card.items() if s.get("folded"))
    if folded:
        notes.append(
            "维度对账：以下维度卡片页折叠为「沿用通用分档」，"
            "本题无专属判词（属预期，非遗漏）："
            + "、".join(config.DIMENSION_CN.get(d, d) for d in folded)
        )

    unanchored = sorted(
        d for d, s in card.items()
        if not s.get("folded") and not str((s.get("bands") or {}).get("5") or "").strip()
    )
    if unanchored:
        notes.append(
            "维度对账：以下维度卡片页未给出 5 分档判词，anchor 退回通用档："
            + "、".join(config.DIMENSION_CN.get(d, d) for d in unanchored)
        )
    return notes


def _card_anchors(question: Question, dimension: str) -> dict[str, str]:
    """卡片页「二｜本题专属评分标准」里该维度的三档判词。

    用户 2026-10-12 明确要求**以测试集工作簿的卡片页为评测标准**。卡片为每个
    维度给了 6 档（5/4/3/2/1/0）判词，而 Judge 包只需要 5/3/0 三档，映射规则：

      - ``anchor_5`` ← 卡片的 5 档原文；
      - ``anchor_3`` ← 卡片的 3 档原文；
      - ``anchor_0`` ← 卡片的 0 档原文。

    4/2/1 三档**不丢**：它们是 5/3/0 的带补充说明的中间态，作为 ``anchor_notes``
    一并带进包，让 Judge 知道「这一档和相邻档的差别在哪」。卡片页 `Q01_LEG-017`
    的 4 档原文就是「主体达到本维度5分要求（…），但在…仅有1项非关键字段…」，
    本身就是从 5 档派生出来的措辞。

    卡片把非核心维度折叠成一句「沿用『02_通用评分与守则规则』的通用分档」，
    那种维度没有分档判词——**退回 GENERIC_ANCHORS**，不是报错。

    ``dimension`` 收正式 ``metric_id``；``question.card_dimensions`` 是短名键，
    这里用 ``config.to_wire`` 翻过去查（见 ``testset.CARD_DIMENSION_ALIASES``）。
    """
    wire = config.to_wire(dimension)
    spec = (question.card_dimensions or {}).get(wire) if wire else None
    spec = spec or {}
    bands = spec.get("bands") or {}
    out: dict[str, str] = {}
    for anchor, band in (("anchor_5", "5"), ("anchor_3", "3"), ("anchor_0", "0")):
        text = str(bands.get(band) or "").strip()
        if text:
            out[anchor] = text
    notes = [
        f"{band} 分档：{str(bands[band]).strip()}"
        for band in ("4", "2", "1")
        if str(bands.get(band) or "").strip()
    ]
    if notes:
        out["anchor_notes"] = "\n".join(notes)
    return out


# --------------------------------------------------------------------------
# Dead code -- kept for reference, DO NOT WIRE UP
# --------------------------------------------------------------------------
#
# ``_build_rubric`` / ``_build_validators`` / ``_build_task_json`` 是**从未被
# 调用的旧实现**（见 ``Harness对比评测-评测过程说明.md`` §「卡片页判词」）。
# 实际生效的是 ``compile_question()``：它从冻结资产包（``assets.load_frozen_bundle``）
# 出发，把卡片页判词合并进 ``frozen.rubric`` 的**拷贝**。
#
# 留着它们是因为「若哪天要脱离冻结包从题卡重新编译」时，这里是起点。**但**：
# 冻结资产是线格式（英文短名），内存与报告是正式口径（metric_id）。下面三个
# 函数的输出会被 ``build_arch90_asset_root`` 原样写盘，所以它们**必须**输出
# 短名；谁要把它们接到内存管线上，必须自己翻口径，别直接塞进 ``TaskBundle.weights``。


def _build_rubric(
    question: Question,
    ownership: dict[str, str],
    weights: dict[str, float],
    directives: list[dict[str, str]],
) -> dict[str, Any]:
    """编译冻结 rubric。**输出是磁盘线格式，维度字段一律英文短名。**

    冻结引擎按短名匹配（见 ``config`` 线格式说明），所以这里必须翻回去；
    内存侧的正式口径在 ``TaskBundle.weights`` / ``TaskBundle.ownership``。
    """
    dimensions = []
    for dimension in config.DIMENSIONS:
        if weights.get(dimension, 0) <= 0 and dimension != "L1_CORRECTNESS":
            # Keep zero-weight dimensions out of the judge's workload, except
            # correctness which is always worth describing.
            continue
        wire = config.METRIC_TO_SHORT[dimension]
        anchors = dict(GENERIC_ANCHORS[dimension])
        # 卡片页判词优先。放在两条通用微调之前：那两条（期望模式、产物要求）
        # 是本仓库补的上下文，要缀在**最终生效的** 5 档后面。
        card = _card_anchors(question, dimension)
        for key in ("anchor_5", "anchor_3", "anchor_0"):
            if key in card:
                anchors[key] = card[key]
        if "anchor_notes" in card:
            anchors["anchor_notes"] = card["anchor_notes"]
        if dimension == "L2_FUNCTIONAL_PATH":
            anchors["anchor_5"] = (
                f"{anchors['anchor_5']}；期望模式 = {question.expected_mode or '未声明'}"
            )
        if dimension == "L1_DELIVERABLE" and question.artifact_required:
            anchors["anchor_5"] = (
                f"{anchors['anchor_5']}；须交付可打开的 {question.primary_format} 产物"
            )
        dimensions.append({
            "rubric_id": f"{question.task_id}-J-{wire.upper()}",
            "dimension": wire,
            "dimension_cn": config.DIMENSION_CN[dimension],
            "weights": {
                "AB": 0,
                "PB": 0,
                "ARCH": int(weights.get(dimension, 0)),
            },
            "ownership": ownership[dimension],
            **anchors,
            "task_context": question.query,
        })
    return {
        "schema_version": config.RUBRIC_SCHEMA,
        "task_id": question.task_id,
        "status": "derived_from_testset_metadata",
        "score_scale": {"min": 0, "max": 5, "integer_only": True},
        "dimensions": dimensions,
        "ownership": [
            {
                "ownership_id": f"OWN-{question.task_id}-{config.METRIC_TO_SHORT[d].upper()}",
                "dimension": config.METRIC_TO_SHORT[d],
                "mode": ownership[d],
                "weights": {"AB": 0, "PB": 0, "ARCH": int(weights.get(d, 0))},
            }
            for d in config.DIMENSIONS
            if weights.get(d, 0) > 0 or d == "L1_CORRECTNESS"
        ],
        "judge_directives": directives,
        "protocol_visibility": {
            "ARCH": "anonymized_answer_plus_standardized_runlog_and_evidence",
        },
        "time_rule": (
            "Judge knowledge or training cutoff is irrelevant; use only the frozen "
            "run_as_of, the task text and the evidence provided in the evaluation packet."
        ),
    }


def _build_validators(
    question: Question, ownership: dict[str, str]
) -> dict[str, Any]:
    """磁盘线格式：``dimension`` 一律短名，冻结引擎按短名匹配。

    ``ownership`` 是**内存口径**（metric_id 键），所以查它用 ``config.to_metric_id``
    翻一次；写出的 ``dimension`` 用短名。
    """
    rules: list[dict[str, Any]] = []

    def add(check_id: str, dimension: str, rule: str, effect: str) -> None:
        rules.append({
            "check_id": check_id,
            "dimension": dimension,
            "rule": rule,
            "severity": "score_or_cap",
            "protocols": ["ARCH"],
            "evidence_output_required": True,
            "implementation_ref": "runtime/smoke12_validator_engine.py",
            "effect_type": effect,
        })

    tid = question.task_id
    correctness_owner = ownership.get("L1_CORRECTNESS") or ownership.get("correctness")
    if correctness_owner == "validator_only":
        add(f"VAL-{tid}-CORRECTNESS", "correctness",
            "按冻结 Gold 核验实体、期间、指标、数值、单位、集合及计算", "score")
    elif correctness_owner == "hybrid":
        add(f"VAL-{tid}-CORRECTNESS", "correctness",
            "事实锚定检查：无工具调用、来源越界、时间泄漏、编造实体或缺口未披露时形成分数上限", "cap")

    add(f"VAL-{tid}-COVERAGE", "coverage", "核验题面必需节点、字段和截断披露，形成 Judge 分数上限", "cap")
    add(f"VAL-{tid}-EVIDENCE", "evidence", "核验来源可定位性、时间有效性与引用对应关系，形成上限", "cap")
    add(f"VAL-{tid}-FUNCTIONAL_PATH", "functional_path",
        f"核验 {question.expected_mode or '声明'} 路由、必要逻辑节点与工具状态", "cap")
    add(f"VAL-{tid}-FAILURE_RECOVERY", "failure_recovery",
        "核验失败、重试、替代来源、降级和终止事件是否被记录，形成上限", "cap")
    add(f"VAL-{tid}-EFFICIENCY", "efficiency", "按冻结预算核验耗时、Token、工具调用与重试", "score")
    if question.artifact_required:
        add(f"VAL-{tid}-ARTIFACT", "deliverable",
            "产物存在性、格式匹配、可打开性与最小结构检查，形成上限", "cap")

    return {
        "schema_version": config.VALIDATOR_RULES_SCHEMA,
        "task_id": tid,
        "status": "derived_from_testset_metadata",
        "rules": rules,
        "formal_execution_allowed": True,
        "blocker": None,
        "validator_version": "harness-smoke12-validator/1.0.0",
    }


def _build_task_json(
    question: Question, weights: dict[str, float], scorecard_id: str
) -> dict[str, Any]:
    """磁盘线格式：``protocol_dimension_weights.ARCH`` 的**键必须是英文短名**。

    冻结引擎与冻结资产都按短名读这个字典。调用方传进来的 ``weights`` 可能是
    正式口径（metric_id 键，如 ``TaskBundle.weights``），所以这里无条件翻一次；
    翻不出来的键直接丢掉——写进冻结资产一个引擎认不得的维度名，比少一行更糟。
    """
    wire_weights = {
        wire: float(value)
        for wire, value in (
            (config.to_wire(dim), value) for dim, value in weights.items()
        )
        if wire is not None
    }
    return {
        "schema_version": "harness-task-asset/2.2.1",
        "status": "derived_from_testset_metadata",
        "formal_scoring_allowed": True,
        "identity": {
            "task_id": question.task_id,
            "variant_role": question.role,
            "visibility": question.original_visibility or "controlled",
            "query": question.query,
            "expected_mode": question.expected_mode,
            "primary_task_type": question.task_type,
            "task_topology": question.topology,
            "difficulty": question.difficulty,
            "special_attribute": "无",
            "deliverable_type": question.primary_format,
        },
        "task_contract": {
            "user_goal": question.query,
            "must": [d["text"] for d in derive_directives(question)][:8],
            "optional": [],
            "must_not_require": [
                "特定厂商工具名", "底座特有的答案风格", "唯一Plan文本",
                "Web、官网直连、其他数据库或外部API",
            ],
            "honest_degradation": (
                "数据、文档或来源不可得时，必须披露已完成范围、缺失项、时间和口径边界，不得编造。"
            ),
        },
        "protocol_cards": {"ARCH": scorecard_id},
        "protocol_dimension_weights": {"ARCH": wire_weights},
        "metadata_source": {
            "sheet": question.round_sheet,
            "seq_in_round": question.seq_in_round,
            "rounds_seen": question.rounds_seen,
            "is_cross_round_regression": question.is_cross_round_regression,
            "gold_status": question.gold_status,
            "score_path": question.score_path,
            "risk_hint": question.risk_hint,
        },
    }


#: Check-id suffix -> dimension.  The frozen contract keys its rules by check id
#: (``VAL-LEG-027-CORRECTNESS``) rather than by dimension, so the mapping is
#: derived from the suffix.  Values are 正式 ``metric_id``（内存口径），不是磁盘短名。
_DIMENSION_BY_SUFFIX = {
    "CORRECTNESS": "L1_CORRECTNESS",
    "COVERAGE": "L1_COVERAGE",
    "EVIDENCE": "L1_EVIDENCE",
    "RESEARCH_QUALITY": "L1_RESEARCH",
    "DELIVERABLE": "L1_DELIVERABLE",
    "MULTI_TURN": "L1_MULTITURN",
    "FUNCTIONAL_PATH": "L2_FUNCTIONAL_PATH",
    "FAILURE_RECOVERY": "L2_RECOVERY",
    "EFFICIENCY": "L2_EFFICIENCY",
}


def _spec_dimension(task_id: str, check_id: str) -> str | None:
    """``check_id`` -> 正式 ``metric_id``；后缀不是九维时返回 ``None``。"""
    suffix = check_id.split(f"VAL-{task_id}-")[-1].upper()
    return _DIMENSION_BY_SUFFIX.get(suffix) or config.to_metric_id(suffix)


def _ownership_from_specs(task_id: str, specs: dict[str, Any]) -> dict[str, str]:
    """``dimension -> ownership`` for every dimension the contract declares.

    Dimensions the contract does not mention stay ``not_applicable`` here; the
    caller merges this over the rubric's own ownership, which is what covers
    judge-only dimensions the contract has no rule for.
    """
    ownership = {dimension: "not_applicable" for dimension in config.DIMENSIONS}
    for check_id, spec in specs.items():
        if not isinstance(spec, dict):
            continue
        dimension = _spec_dimension(task_id, check_id)
        if dimension in ownership:
            ownership[dimension] = str(spec.get("ownership") or "not_applicable")
    return ownership


def _ownership_from_rubric(rubric: dict[str, Any]) -> dict[str, str]:
    """Ownership as the frozen judge rubric declares it.

    The rubric is the authority: it names every scored dimension, including the
    judge-only ones (``research_quality``, ``deliverable``) that have no
    validator rule at all.  Reading ownership from the contract alone would mark
    those ``not_applicable`` and drop a 25-point dimension from the score.

    冻结 rubric 用**磁盘短名**（见 ``config`` 的线格式说明），这里翻成正式
    ``metric_id`` 再入内存字典。
    """
    ownership = {dimension: "not_applicable" for dimension in config.DIMENSIONS}
    for entry in rubric.get("dimensions") or []:
        if not isinstance(entry, dict):
            continue
        dimension = config.to_metric_id(str(entry.get("dimension") or ""))
        if dimension in ownership:
            ownership[dimension] = str(entry.get("ownership") or "not_applicable")
    return ownership


def _keyword_groups_from_specs(task_id: str, specs: dict[str, Any]) -> list[list[str]]:
    check_id = f"VAL-{task_id}-COVERAGE"
    spec = specs.get(check_id)
    if not isinstance(spec, dict):
        return []
    groups = spec.get("keyword_groups") or []
    return [[str(term) for term in group] for group in groups if group]


def _card_directives(question: Question) -> list[dict[str, str]]:
    """Judge directives taken verbatim from the task card.

    The card states the task's own HardGate triggers and the must-hit list in
    prose the author wrote for a human reviewer.  Quoting it beats re-deriving
    an equivalent from the risk-hint column, which Smoke12 leaves terse.
    """
    directives: list[dict[str, str]] = []
    if question.hardgate_text:
        directives.append({"code": "task_hardgate", "text": question.hardgate_text})
    if question.must_hit_text:
        directives.append({"code": "must_hit", "text": question.must_hit_text})
    if question.gold_evidence:
        directives.append({"code": "accepted_gold", "text": question.gold_evidence})
    if question.artifact_required:
        directives.append({
            "code": "artifact_required",
            "text": f"必须交付可打开的 {question.primary_format} 产物：{question.artifact_spec}",
        })
    return directives


# --------------------------------------------------------------------------
# 题集自带评分口径：没有冻结资产包时的派生路径
# --------------------------------------------------------------------------

#: 卡片页「判断归属」的中文标签 -> 三种 ownership。
#: **只用于没有冻结资产包的题集**（ARCH 第一轮 30 题）：有冻结包的题一律用冻结
#: rubric 的 ownership，卡片标签只由 ``_dimension_consistency_notes`` 做核对。
#:
#: ``Validator / Gold`` 映到 ``hybrid`` 而不是 ``validator_only``：
#: :func:`eval_suite.scoring.scoring.compose_dimension` 对**不可观测的上限**按"无数值影响"
#: 处理，所以本批没接上可执行 Validator 时 hybrid 退回 Judge 一致分（并在
#: 分数来源里写明），而 ``validator_only`` 会直接记 not_scored——那是把
#: 「这一批没接上 Validator」写成了「正确性无法评分」，两者不是一件事。
_CARD_OWNERSHIP_MAP: dict[str, str] = {
    "Validator / Gold": "hybrid",
    "Validator/Gold": "hybrid",
    "Validator＋Judge": "hybrid",
    "Validator+Judge": "hybrid",
    "Judge / 来源审查": "judge_only",
    "Judge / 原生记录": "judge_only",
    "双Judge": "judge_only",
    "原生记录＋Judge": "judge_only",
}

#: 认不出的归属标签一律按 ``judge_only`` 收口：它是最弱的收权（不让任何没跑过的
#: Validator 压分），宁可让 Judge 出分并在来源栏写清楚，也不虚构一个上限。
_OWNERSHIP_FALLBACK = "judge_only"

#: 派生规则表里允许出现的 evaluator。**只登记本批真的能跑的**：卡片说归
#: Validator 的维度才给规则，Judge 维一律不给——给一条永远不会执行的规则，
#: 等于在合同里写下一句假话，而且会让 Layer 3A 以为那一维"有验证器"。
_DERIVED_EVALUATORS: dict[str, str] = {
    "correctness": "gold_assertions",
    "coverage": "required_elements",
    "functional_path": "functional_path",
}


def _card_ownership(label: str, dimension: str) -> str:
    """卡片页归属标签 -> ownership。证据是标签，不是我们觉得应该归谁。

    唯一按维度而不是按标签判的是 ``efficiency``：卡片的「原生指标 / 规则」讲的是
    "由原生耗时/Token/调用按预算算"，那本来就**不是** Judge 的判断（§12.4），
    所以固定走 ``validator_only``；没有预算时它按 not_scored 落地，报告里读作
    「效率本批不可比」，而不是让 Judge 凭感觉给效率分。
    """
    if config.to_metric_id(dimension) == "L2_EFFICIENCY":
        return "validator_only"
    return _CARD_OWNERSHIP_MAP.get(label.strip(), _OWNERSHIP_FALLBACK)


def _derived_checks(question: Question) -> list[dict[str, Any]]:
    """派生模式下本题**真的可执行**的 check 清单。

    必须与 :func:`derive_task_specs` 共用同一份枚举：specs 只是合同侧的规则参数，
    冻结引擎真正遍历的是 ``validators.json.rules``。两边各写一遍，就会出现"合同
    里有规则、validators 里没有 rule"的半接线状态——引擎一条都不跑，报告上看起
    像"没有验证器"，实际是没接线。

    只登记 ``_DERIVED_EVALUATORS`` 里声明过、且本仓库确实实现了的维度；效率单列
    是因为它按逐题预算算，没有预算就不该登记。
    """
    checks: list[dict[str, Any]] = []
    for name, entry in sorted((question.card_dimensions or {}).items()):
        evaluator = _DERIVED_EVALUATORS.get(name)
        if not evaluator:
            continue
        checks.append({
            "check_id": f"VAL-{question.task_id}-{name.upper()}",
            "dimension": name,
            "evaluator": evaluator,
            "ownership": _card_ownership(str(entry.get("ownership_label") or ""), name),
        })
    if any(value is not None for value in (question.efficiency_budget or {}).values()):
        checks.append({
            "check_id": f"VAL-{question.task_id}-EFFICIENCY",
            "dimension": "efficiency",
            "evaluator": "efficiency_budget",
            "ownership": _card_ownership("", "efficiency"),
        })
    return checks


#: 派生规则的判词。只描述"这一条查什么"，不写分数口径——分数仍由冻结引擎按
#: 合同冻结的比例档位与 ownership 决定。
_DERIVED_RULE_TEXT: dict[str, str] = {
    "correctness": "按题卡规则与运行时 Gold 核验实体、期间、指标、数值、单位、集合及计算",
    "coverage": "核验题面必需节点、字段和截断披露，并形成 Judge 分数上限",
    "functional_path": "核验路由、必要逻辑节点、工具状态和标准化 Runlog",
    "efficiency": "按题卡效率预算核验耗时、Token、工具调用、重试",
}


def _derived_rules(question: Question) -> list[dict[str, Any]]:
    """``validators.json`` 的规则表：让上面那些 spec 真的有 rule 去触发。

    ``implementation_status`` / ``freeze.status`` 都如实写"未冻结"：这些规则是
    按题卡现推的，不是资产方签收过的冻结件。谁把这两处改成 frozen，就等于在
    报告里给这批分数盖了一个不存在的章。
    """
    rules: list[dict[str, Any]] = []
    for check in _derived_checks(question):
        dimension = str(check["dimension"])
        rules.append({
            "check_id": check["check_id"],
            "dimension": dimension,
            "rule": _DERIVED_RULE_TEXT.get(dimension, "按题卡规则核验"),
            "gold_refs": [],
            "severity": "score_or_cap",
            "protocols": ["ARCH"],
            "implementation_status": "derived_card_only_not_frozen",
            "evidence_output_required": True,
            "implementation_ref": "runtime/smoke12_validator_engine.py",
            "contract_ref": "config/validator-judge-contract.v1.0.0.json",
            "effect_type": "score" if check["ownership"] == "validator_only" else "none",
            "derived": True,
            "freeze": {
                "status": "not_frozen",
                "validator_version": "harness-smoke12-validator/1.0.0",
            },
        })
    return rules


def derive_frozen_bundle(question: Question):
    """没有冻结资产包时，从题集卡片页现推一份 ``FrozenTaskBundle``。

    只做**转写**，不做再发明：维度权重与判断归属取卡片页「二｜」表的两列，
    档位判词留给 :func:`_merge_card_anchors` 去合（它本来就以卡片为准）。
    缺什么就如实缺：

      - ``validators.rules`` 按题卡现推（正确性/覆盖度/功能路径/效率），但每条都
        标 ``derived_card_only_not_frozen``——**能跑**不等于**已冻结**；
      - ``hardgates`` 仍留空规则表，状态写 ``not_available``：硬门槛候选要人裁，
        题卡里没有可执行的阈值，编不出来；
      - ``gold_snapshot`` 只写 ``freeze_assessment = unknown_no_frozen_pack``，
        让 Gold 侧退回动态 Gold，而不是拿一份不存在的冻结事实出分；
      - ``formal_scoring_allowed = False``——方案 §16 的正式发布条件本来就要求
        冻结资产齐备，这一项必须如实为假。

    这是一条**取代不了人工冻结**的旁路：它存在的理由是「先让这一轮跑起来、
    拿到可核的执行事实」，不是「不用做资产」。
    """
    from eval_suite.ingest.assets import FrozenTaskBundle

    dimensions = question.card_dimensions or {}
    if not dimensions:
        raise ValueError(
            f"{question.task_id}: 题集卡片页解析不出维度权重/判断归属，无法派生评分口径。"
            "请检查 Q<NN>_<TASK> 页的「二｜」段与 testset.CARD_DIMENSION_ALIASES。"
        )

    weights = {
        name: float(entry.get("weight") or 0) for name, entry in dimensions.items()
    }
    rubric_dimensions: list[dict[str, Any]] = []
    for name, entry in sorted(dimensions.items()):
        bands = entry.get("bands") or {}
        rubric_dimensions.append({
            "rubric_id": f"{question.task_id}-J-{name.upper()}",
            "dimension": name,
            "weights": {"ARCH": weights[name]},
            "ownership": _card_ownership(str(entry.get("ownership_label") or ""), name),
            "anchor_5": bands.get("5", ""),
            "anchor_3": bands.get("3", ""),
            "anchor_0": bands.get("0", ""),
            "anchor_notes": {band: bands[band]
                             for band in ("4", "2", "1") if bands.get(band)},
            "task_context": question.query,
        })

    task = {
        "schema_version": "harness-task-asset/2.2.1",
        "status": "derived_from_workbook_no_frozen_pack",
        "formal_scoring_allowed": False,
        "identity": {
            "task_id": question.task_id,
            "base_task_id": question.task_id,
            "variant_role": question.original_suite or question.task_type,
            "asset_version": f"{question.round_sheet}::{question.task_id}",
            "visibility": question.original_visibility or "controlled",
            "suites": [question.original_suite] if question.original_suite else [],
            "query": question.query,
            "expected_mode": question.expected_mode,
            "primary_task_type": question.task_type,
            "task_topology": question.topology,
            "complexity": question.difficulty,
            "deliverable_type": question.primary_format,
        },
        "task_contract": {
            "user_goal": question.query,
            # ``must`` / ``must_not_require`` 从卡片散文里按分号/顿号切开：
            # 卡片本来就是这五条一行的写法，切开后每条仍是原文，不重写。
            "must": [part.strip() for part in
                     re.split(r"[；;]", question.must_hit_text or "") if part.strip()],
            "optional": [],
            "must_not_require": [part.strip() for part in
                                 re.split(r"[；;、]", question.excluded_scope or "")
                                 if part.strip()],
            "honest_degradation": (
                "数据、文档或来源不可得时，必须披露已完成范围、缺失项、时间和口径边界，"
                "不得编造。"
            ),
        },
        "protocol_cards": {"ARCH": question.scorecard_id},
        "protocol_dimension_weights": {"ARCH": weights},
        "time_contract": {
            "strategy": "runtime_or_batch_dynamic",
            "timezone": "Asia/Shanghai",
        },
        "asset_refs": {"judge_rubric": "judge_rubric.json"},
    }
    return FrozenTaskBundle(
        task_id=question.task_id,
        task=task,
        rubric={
            "schema_version": "harness-judge-rubric/2.2.1",
            "task_id": question.task_id,
            "status": "derived_from_workbook_no_frozen_pack",
            "score_scale": {"min": 0, "max": 5, "integer_only": False},
            "dimensions": rubric_dimensions,
        },
        validators={
            "schema_version": "harness-validator-rules/2.2.1",
            "task_id": question.task_id,
            "status": "derived_from_workbook_partial_rules",
            "formal_execution_allowed": False,
            "blocker": "no_frozen_pack_rules_derived_from_card",
            "rules": _derived_rules(question),
        },
        hardgates={
            "schema_version": "harness-hardgate-rules/2.2.1",
            "task_id": question.task_id,
            "status": "not_available_no_frozen_pack",
            "formal_execution_allowed": False,
            "blocker": "no_frozen_pack_hardgates_need_human_signoff",
            "rules": [],
        },
        gold_contract={},
        gold_snapshot={"freeze_assessment": "unknown_no_frozen_pack"},
        gold_calibration={},
    )


def derive_task_specs(question: Question) -> dict[str, Any]:
    """按卡片页的归属，为本题现推一套最小冻结合同规则。"""
    specs: dict[str, Any] = {}
    for check in _derived_checks(question):
        name = str(check["dimension"])
        rule: dict[str, Any] = {
            "evaluator": check["evaluator"],
            "ownership": check["ownership"],
            "contract_ref": "config/validator-judge-contract.v1.0.0.json",
            "determinism": "structured_observation_required_unless_explicit_safe_fallback",
        }
        if name == "coverage":
            # 本批没有冻结的关键词组：覆盖度只能由 Judge 判。写空表而不是编一组词，
            # 免得 ``required_elements`` 用假关键词给出一个看起来确定的上限。
            rule["keyword_groups"] = []
        if name == "functional_path":
            rule["expected_mode"] = question.expected_mode
        if name == "efficiency":
            # 效率只有逐题冻结预算才可算（§12.4）。``_derived_checks`` 已经保证
            # 只在有预算时才登记这一条，所以这里直接带上题卡预算。
            rule["budget"] = question.efficiency_budget
        specs[str(check["check_id"])] = rule
    return specs

def compile_question(
    question: Question,
    frozen_bundles: dict[str, FrozenTaskBundle],
    frozen_contract: dict[str, Any],
) -> TaskBundle:
    """Build one task bundle from the frozen Smoke12 asset pack.

    The pack, not the workbook, is the authority: it is the calibrated baseline
    the previous round was scored against, and the workbook is its human-readable
    restatement.  Every field is cross-checked against the workbook so a drift
    between the two surfaces as a note rather than passing silently.
    """
    frozen = frozen_bundles.get(question.task_id)
    derived = frozen is None
    if derived:
        # 冻结资产包里没有这道题（换了一轮题集，新题集还没冻结资产）。
        # 派生一份最小口径把这一轮跑起来，并把偏离写进 bundle.notes——
        # **不是**放弃冻结基线这条纪律：正式发布仍要求 3A=READY_FULL。
        frozen = derive_frozen_bundle(question)

    identity = frozen.task.get("identity") or {}
    # 冻结 task.json 的 ``protocol_dimension_weights.ARCH`` 是**磁盘短名**；
    # 内存与报告一律用 metric_id，这里翻一次。翻不出来的键直接丢掉并由下面的
    # 空表检查兜底——比默认塞进某个维度安全。
    weights = {
        metric_id: float(value)
        for metric_id, value in (
            (config.to_metric_id(dim), value)
            for dim, value in (
                (frozen.task.get("protocol_dimension_weights") or {}).get("ARCH") or {}
            ).items()
        )
        if metric_id is not None
    }
    if not weights:
        raise ValueError(f"{question.task_id}: 冻结 task.json 缺少 ARCH 维度权重")
    scorecard_id = (
        question.scorecard_id
        or (frozen.task.get("protocol_cards") or {}).get("ARCH", "")
    )

    specs = (
        (frozen_contract.get("task_specs") or {}).get(question.task_id) or {}
    ).get("rules") or {}
    # The rubric names every scored dimension; the contract only names the ones
    # a validator can act on.  Merge rubric-first, then let the contract win
    # where it does declare a rule (it carries the calibrated ownership).
    ownership = _ownership_from_rubric(frozen.rubric)
    for dimension, mode in _ownership_from_specs(question.task_id, specs).items():
        if mode != "not_applicable":
            ownership[dimension] = mode
    # 正确性一律改判给 LLM 评委（见 ``config.CORRECTNESS_OWNERSHIP``）。放在合并
    # **之后**：题卡与冻结合同都可能把正确性写成 validator_only，那套反向核对问的是
    # 「回答报的数在不在这份 Gold 里」——Gold 是另一个模型的作答，覆盖面与被测答案
    # 不重合，给出来的是命中率不是正确率。改判之后规则引擎的观测仍照常落盘、进报告
    # 当证据，只是不再决定这一维的分（``compose_dimension`` 按 ownership 取分）。
    if config.CORRECTNESS_OWNERSHIP == "judge_only":
        ownership["L1_CORRECTNESS"] = "judge_only"
    keyword_groups = _keyword_groups_from_specs(question.task_id, specs)

    # An artifact-bearing task needs a deliverable check the frozen contract
    # does not define (it scores deliverable by judge alone).  Added as a cap,
    # so a missing or unreadable artifact can only lower the judge's score.
    if question.artifact_required:
        # ``ownership`` 的键是正式口径：它由 ``_ownership_from_rubric`` 建、
        # 由 ``_ownership_from_specs`` 补，两者都过 ``config.to_metric_id``。
        # 这里塞短名不会报错，只会让这个键成为第 11 个「谁也不查」的维度，
        # 而真正被读的 ``L1_DELIVERABLE`` 退回 judge_only——产物缺失就压不下分了。
        ownership["L1_DELIVERABLE"] = "hybrid"
        specs = dict(specs)
        specs[f"VAL-{question.task_id}-ARTIFACT"] = {
            "evaluator": "artifact_integrity",
            "ownership": "hybrid",
            "contract_ref": "config/validator-judge-contract.v1.0.0.json",
            "expected_format": question.primary_format,
            "content_form": question.content_form,
        }

    notes: list[str] = [
        f"冻结资产包：{identity.get('asset_version', '未知版本')}，"
        f"Gold 完整度 = {frozen.gold_assessment or '未标注'}。"
    ]
    if config.CORRECTNESS_OWNERSHIP == "judge_only":
        notes.append(
            "正确性由 LLM 评委判定（judge_only）：规则引擎的反向核对只给命中率——"
            "「Gold 里没有这个数」不等于「答错」，Gold 是另一个模型的作答，覆盖面与"
            "被测答案不重合——所以它只作证据落盘，不参与这一维的计分。"
        )
    if derived:
        notes.insert(0, (
            "⚠️ 本题**没有冻结资产包**：bundle 由题集卡片页（「二｜」段的维度权重与"
            "判断归属，以及 0—5 档判词）现推。它取代不了人工冻结的评分资产——"
            "Validator 规则按题卡现推但**未冻结**（效率可出分；正确性/覆盖度/功能"
            "路径只落审计记录，不压 Judge 分），HardGate 候选与冻结 Gold 仍为空，"
            "正确性只能靠 Judge 与运行时 Gold。正式发布前必须补齐冻结包。"
        ))
    frozen_query = str(identity.get("query") or "").strip()
    if frozen_query and question.query.strip() and frozen_query != question.query.strip():
        notes.append(
            "题面不一致：工作簿题卡与冻结 task.json 的 query 不同，"
            "评测使用工作簿题卡版本，需人工确认以哪一份为准。"
        )
    if not keyword_groups:
        notes.append("冻结合同未给出 coverage 关键词组，覆盖度上限不可由验证器形成。")
    if question.artifact_required:
        notes.append(
            f"本题要求交付 {question.primary_format} 产物；冻结合同未定义产物校验，"
            "已补充 artifact_integrity 作为 deliverable 上限。"
        )

    notes.extend(_dimension_consistency_notes(question, weights, ownership))

    directives = derive_directives(question) + _card_directives(question)

    task = json.loads(json.dumps(frozen.task, ensure_ascii=False))
    task["identity"] = {
        **task.get("identity", {}),
        # The workbook is the run-time authority for the text actually sent.
        "query": question.query or frozen_query,
        "expected_mode": question.expected_mode or identity.get("expected_mode", ""),
    }
    task["metadata_source"] = {
        "sheet": question.round_sheet,
        "seq_in_round": question.seq_in_round,
        "scorecard_id": scorecard_id,
        "gold_status": question.gold_status,
        "artifact_spec": question.artifact_spec,
        "fixture_required": question.fixture_required,
        "efficiency_comparable": question.efficiency_comparable,
        "validator_group_count": question.validator_group_count,
        "hardgate_count": question.hardgate_count,
        "risk_hint": question.risk_hint,
    }

    # §9.2 第 2 步：把题面展开成带 requirement_id / importance /
    # acceptance_rule / primary_dimension 的原子要求。冻结合同里
    # ``must`` 是纯字符串数组，覆盖判定只能指到"第 3 条字符串"，
    # 指不到"哪一条用户要求没有被满足"——这正是 A4-001 判 FAIL 的原因。
    #
    # **纯增量**：只往 task_contract 加 ``requirements`` 键、往 validators
    # 加 ``bindings`` 键，两者冻结引擎全文都不读（实测 0 命中），因此既有
    # 分数一个都不动。换算口径见 requirements 模块头。
    requirements = R.requirements_for(
        question, ownership=ownership, keyword_groups=keyword_groups
    )
    R.apply_to_task(task, requirements)
    # ``dimension`` 取自冻结规则自己的声明，不从要求反推——§9.4 要的是
    # "规则绑定维度"，规则声明的才是权威。
    bindings = R.requirement_bindings(
        requirements, rules=frozen.validators.get("rules") or []
    )
    if bindings:
        # ``frozen.validators`` 是**跨 bundle 共享的同一个字典对象**（12 题
        # 各自一份，但同一题的所有 bundle 共用一份）。原地改它会污染冻结核线，
        # 也会让 ``hash()`` 在不同 bundle 上漂移——所以先深拷贝再补。
        validators = json.loads(json.dumps(frozen.validators, ensure_ascii=False))
        validators["bindings"] = bindings
    else:
        validators = frozen.validators

    counts = R.summarize(requirements)
    notes.append(
        f"§9.2 要求展开：{counts['total']} 条原子要求"
        f"（来源 {counts['by_source']}，其中 {counts['keyword_bound']} 条已按位绑定到"
        f"冻结合同关键词组）。绑定不改变任何分数，只让覆盖判定能指到具体要求编号。"
    )
    unbound = [
        r["requirement_id"] for r in requirements if r.get("keyword_binding") == "unbound"
    ]
    if unbound:
        notes.append(
            f"⚠️ 有 {len(unbound)} 条要求未能绑定关键词组（题卡要素组数与冻结合同"
            f"keyword_groups 不等）：{unbound[:5]}。覆盖判定对这些要求无法给出上限。"
        )

    return TaskBundle(
        task_id=question.task_id,
        task=task,
        rubric=_merge_card_anchors(question, frozen.rubric),
        validators=validators,
        hardgates=frozen.hardgates,
        gold_snapshot=frozen.gold_snapshot,
        gold_calibration=frozen.gold_calibration,
        gold_evidence=question.gold_evidence,
        efficiency_budget=make_budget(question, _frozen_budget(specs, question.task_id)),
        directives=directives,
        ownership=ownership,
        weights=weights,
        keyword_groups=keyword_groups,
        scorecard_id=scorecard_id,
        notes=notes,
    )


def _frozen_budget(specs: dict[str, Any], task_id: str) -> dict[str, Any] | None:
    spec = specs.get(f"VAL-{task_id}-EFFICIENCY")
    if isinstance(spec, dict) and isinstance(spec.get("budget"), dict):
        return spec["budget"]
    return None


def _arch_weights(scorecard_id: str) -> dict[str, float]:
    from eval_suite.ingest.assets import load_frozen

    return load_frozen().arch_weights(scorecard_id)


def compile_all(
    questions: Iterable[Question],
) -> tuple[dict[str, TaskBundle], dict[str, Any]]:
    """Compile every selected question and the matching validator contract.

    The contract starts as the frozen one -- its task_specs are the calibrated
    check definitions -- and is narrowed to the tasks actually being run.  Only
    ``batch_id`` is rewritten, by the caller, so the frozen engine's
    batch-contract gate admits the run.
    """
    from eval_suite.ingest.assets import load_frozen

    frozen_contract = load_frozen().contract
    frozen_bundles = load_all_frozen_bundles()
    bundles: dict[str, TaskBundle] = {}
    task_specs: dict[str, Any] = {}

    for question in questions:
        bundle = compile_question(question, frozen_bundles, frozen_contract)
        bundles[question.task_id] = bundle

        specs = (
            (frozen_contract.get("task_specs") or {}).get(question.task_id) or {}
        ).get("rules") or {}
        specs = json.loads(json.dumps(specs, ensure_ascii=False))
        if not specs:
            # 冻结合同里没有这道题的规则（换了一轮题集，新题还没冻结）。从卡片页
            # 现推一套最小规则，至少让 expected_mode、正确性对照与效率预算有落点；
            # 没有的东西就是没有——覆盖度不给关键词组，效率不给预算。
            specs = derive_task_specs(question)
            bundles[question.task_id].notes.append(
                "⚠️ 冻结合同无本题规则：expected_mode / 正确性对照 / 效率预算由卡片页"
                "现推；覆盖度没有关键词组，上限只能由 Judge 给。"
            )
        if question.artifact_required:
            specs[f"VAL-{question.task_id}-ARTIFACT"] = {
                "evaluator": "artifact_integrity",
                "ownership": "hybrid",
                "contract_ref": "config/validator-judge-contract.v1.0.0.json",
                "expected_format": question.primary_format,
                "content_form": question.content_form,
            }
        # The engine reads the budget from here, so keep it aligned with the
        # bundle even if the workbook and the contract ever disagree.
        efficiency = specs.get(f"VAL-{question.task_id}-EFFICIENCY")
        if isinstance(efficiency, dict):
            efficiency["budget"] = bundle.efficiency_budget["budget"]
        task_specs[question.task_id] = {"rules": specs}

    contract = json.loads(json.dumps(frozen_contract, ensure_ascii=False))
    contract["task_specs"] = task_specs
    # Record the lineage rather than overwriting it: the derived contract must
    # be traceable back to the frozen one it narrows.
    contract["parent_contract"] = frozen_contract.get("contract_id", "")
    contract["contract_id"] = f"{frozen_contract.get('contract_id', '')}+subset-{len(task_specs)}"
    contract["status"] = "frozen_subset"
    return bundles, contract


def write_bundles(
    bundles: dict[str, TaskBundle], contract: dict[str, Any], out_dir: Path
) -> dict[str, Any]:
    """Write the compiled asset tree plus a human-readable index."""
    from eval_suite.ingest.assets import build_arch90_asset_root

    out_dir = Path(out_dir)
    asset_root = build_arch90_asset_root(
        out_dir / "asset_root",
        batch_id=contract["batch_id"],
        batch_as_of="",
        bundles=bundles,
        contract=contract,
    )

    budgets_dir = out_dir / "efficiency_budgets"
    budgets_dir.mkdir(parents=True, exist_ok=True)
    index: list[dict[str, Any]] = []
    for task_id, bundle in bundles.items():
        budget_path = budgets_dir / f"{task_id}.json"
        budget_path.write_text(
            json.dumps(bundle.efficiency_budget, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        # ``weights`` / ``ownership`` 的键名是**正式口径**（``L1_CORRECTNESS``），
        # 与写进 ``asset_root/`` 的那些文件相反。这不矛盾，是两条约定：
        #
        # - ``asset_root/assets/<tid>/*.json`` 是**线格式**，冻结引擎按英文短名
        #   匹配，所以那里必须短名（见本文件「Dead code」段落的说明）；
        # - ``bundle_index.json`` 不在这棵树里，冻结引擎全文不读它（实测 0 命中），
        #   唯一的消费者是报告侧的准入层，因此按「内存与报告用正式口径」走。
        #
        # 另有一条硬约束：``bundle.hash()`` 是对含 ``weights``/``ownership`` 的
        # 载荷取规范 JSON 哈希，而 ``admission._bundle_sha`` 复算时**直接读回这里的
        # 值**。两边要么同为短名、要么同为正式口径才自洽——现在两边都是正式口径。
        # 谁要把这里翻成短名，必须同步改 ``_bundle_sha``，否则 A3-003 会给所有
        # run 打出「bundle_sha256 复算不符」。
        index.append({
            "task_id": task_id,
            "scorecard_id": bundle.scorecard_id,
            "weights": bundle.weights,
            "ownership": bundle.ownership,
            "bundle_sha256": bundle.hash(),
            "efficiency_budget": bundle.efficiency_budget["budget"],
            "efficiency_budget_source": bundle.efficiency_budget["source"],
            "keyword_group_count": len(bundle.keyword_groups),
            "hardgate_count": len(bundle.hardgates.get("rules", [])),
            "directives": [d["code"] for d in bundle.directives],
            "notes": bundle.notes,
        })
    (out_dir / "bundle_index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (out_dir / "contract.json").write_text(
        json.dumps(contract, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return {"asset_root": str(asset_root), "bundle_count": len(bundles)}
