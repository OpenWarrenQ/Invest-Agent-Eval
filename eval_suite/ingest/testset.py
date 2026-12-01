"""Read the Smoke12 evaluation workbook into question records.

The workbook is ``Smoke12_12题评分资产_人阅版_v1.4.xlsx``.  It is the human-readable
twin of the frozen ``01_Smoke12正式冻结基线`` asset pack: its twelve ``Q<NN>_<TASK>``
cards restate, in prose, exactly the rubric that pack encodes in JSON, and every
card's 完整题面 is byte-identical to that task's ``task.json`` query.

Three sheets carry the machine-usable metadata:

``01_12题资产总览``   mode, task type, topology, complexity, ARCH scorecard,
                      Gold type, fixture/artifact requirements, budgets
``03_12题技术指标``   the four efficiency budgets, validator element-group count
``Q<NN>_<TASK>``      the full question text and the per-dimension rubric

Header rows are located by content rather than by a hard-coded index, because
the cards carry a title block above the table that varies in height.
"""
from __future__ import annotations

import json
import random
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from openpyxl import Workbook, load_workbook

SHEET_OVERVIEW = "01_12题资产总览"
SHEET_RULES = "02_通用评分与守门规则"
SHEET_TECH = "03_12题技术指标"

#: 题集换轮次后 sheet 名里的题数会变（``01_12题资产总览`` → ``01_30题资产总览``），
#: 所以三张元数据表按「<编号>_…<中文名>」**现取**，取不到再退回上面的固定名。
#: 只按编号前缀 + 中文名匹配，不写死题数——上一版把 ``12`` 写进常量，换题集时
#: 报的是「找不到 01_12题资产总览」，看不出真正原因是题数变了。
_SHEET_PATTERNS: dict[str, re.Pattern[str]] = {
    "overview": re.compile(r"^\d+_.*资产总览$"),
    "rules": re.compile(r"^\d+_.*通用评分.*守门规则$"),
    "tech": re.compile(r"^\d+_.*技术指标$"),
}


def resolve_sheets(sheets: Iterable[str]) -> dict[str, str]:
    """定位总览 / 通用规则 / 技术指标三张元数据表。

    **技术指标页可以缺**：ARCH 第一轮 30 题的交付包没有这一页（预算是
    ``record_actual_limit_if_visible_else_unknown``，本就不冻结预算），此时各题
    预算读到 ``None``，效率维度按 §12.4 记 HOLD 而不是折 0。缺页不算错，
    缺到连总览都没有才是错——那种情况由 ``_rows()`` 抛出「哪张表不见了」。
    """
    names = list(sheets)
    resolved: dict[str, str] = {}
    for key, pattern in _SHEET_PATTERNS.items():
        resolved[key] = next((name for name in names if pattern.match(name)), "")
    resolved["overview"] = resolved["overview"] or SHEET_OVERVIEW
    resolved["rules"] = resolved["rules"] or SHEET_RULES
    resolved["tech"] = resolved["tech"] or SHEET_TECH
    return resolved

#: Card sheets are named ``Q01_LEG-017`` etc.  They are the authority for the
#: question text; the overview only carries a short label.
CARD_RE = re.compile(r"^Q\d+_(?P<task_id>.+)$")
SCORECARD_RE = re.compile(r"(ARCH-[A-Z]+)")

#: 总览页与 03 技术指标页里的「任务标识列」标题。按优先级排：ARCH 第一/二轮与
#: Smoke12 用 ``任务ID``，ARCH 第三轮用 ``题号``。顺序即优先级。
TASK_ID_HEADERS: tuple[str, ...] = ("任务ID", "题号")


@dataclass
class Question:
    """One Smoke12 task, plus provenance and the frozen execution budgets."""

    task_id: str
    round_index: int
    round_sheet: str
    seq_in_round: int
    query: str
    role: str = ""
    regression_source: str = ""
    original_suite: str = ""
    original_visibility: str = ""
    domain_l1: str = ""
    domain_l2: str = ""
    task_type: str = ""               # 数据查询 / 研究分析 / 筛选与清单 / 文档交付
    topology: str = ""
    expected_mode: str = ""           # Direct / Dynamic
    #: ``expected_mode`` 是从哪一格读到的（``总览页／路由`` 之类）。合同要按出处
    #: 回查，写死一个来源在换题集后就会指向不存在的列。
    expected_mode_source: str = ""
    mode_reason: str = ""
    difficulty: str = ""              # L1 / L2 / L3
    legacy_deliverable: str = ""
    output_channel: str = ""
    primary_format: str = ""
    content_form: str = ""
    artifact_required: bool = False
    delivery_reason: str = ""
    gold_status: str = ""
    score_path: str = ""
    inclusion_reason: str = ""
    risk_hint: str = ""
    user_confirmation: str = ""
    review_note: str = ""
    review_note2: str = ""
    final_decision: str = ""

    #: Smoke12-specific metadata, read from the overview and technical sheets.
    scorecard_id: str = ""            # ARCH-DATA / ARCH-RESEARCH / ...
    artifact_spec: str = ""           # 产物要求 cell, verbatim
    fixture_required: bool = False
    efficiency_comparable: str = ""
    validator_group_count: int = 0
    hardgate_count: int = 0
    budget_latency_seconds: float | None = None
    budget_tool_calls: float | None = None
    budget_billable_tokens: float | None = None
    budget_retries: float | None = None

    #: 「03_12题技术指标」里**已经冻结**的三列，逐字保留。它们不是评分输入，
    #: 而是 ``process_contract`` 的素材：Layer 2 的文档要求「先冻结允许工具集合和
    #: 等价路径」，资产里现有的就这两列（外加同页的字段口径说明）。解析成结构化
    #: 合同是 ``process_contract`` 的事，这里只负责把原文带过边界。
    capability_path: str = ""         # 预期能力路径
    reference_tools: str = ""         # 参考工具（非强制）
    trace_requirement: str = ""       # Trace要求
    #: ``reference_tools`` 是从哪儿读来的。两种写法：题卡「六｜技术执行要求」→
    #: 「模式/能力路径/工具参考」那一格（新版题集），或 ``03_12题技术指标／
    #: 参考工具（非强制）`` 一列（旧版题集）。冻结进过程合同时逐字带过去，
    #: 事后能回答「P 的分母是按资产哪一格算的」——只写一个笼统来源答不了。
    reference_tools_source: str = ""

    #: Card prose carried onto the record so the rubric compiler and the judge
    #: prompt can quote the task's own wording rather than a paraphrase.
    hardgate_text: str = ""           # 本题HardGate + 通用HardGate
    must_hit_text: str = ""           # 必须命中/核验（人工评分要求）
    gold_evidence: str = ""           # 已采纳Gold
    validator_elements: str = ""      # Validator必核要素（自动覆盖检查）
    frozen_query: str = ""            # task.json 中的 query，用于一致性校验

    #: 卡片页「二｜本题专属评分标准」的原始解析结果：逐维度权重、归属标签与
    #: 分档判词。**这是评测标准的真身**——用户 2026-10-12 明确要求以卡片页为准。
    #: 权重用于和冻结资产包对账（不一致要报警）；分档判词由 `compile_rubrics`
    #: 覆盖进 bundle 的 anchor，见那里的 ``_card_anchors``。
    card_dimensions: dict[str, Any] = field(default_factory=dict)
    #: 卡片页「四｜」段「已排除」小节：本题**不纳入评分**的对象。编译期写进
    #: ``judge_rubric.dimensions[].exclusions``，满足证据组 ``RES-RUBRIC`` 的必填项。
    #: 注意它只落在卡片声明过的维度上——冻结 rubric 里没有 ``multi_turn``，
    #: **不得为它合成一条**。
    excluded_scope: str = ""          # 已排除
    #: 卡片页出现但 `CARD_DIMENSION_ALIASES` 认不出的维度名——须报警，不能吞。
    card_unknown_dimensions: list[str] = field(default_factory=list)
    #: 卡片页「二｜」表的权重与 ``03_…技术指标`` 页九个权重列对不上的项。两份都是
    #: 签收版本的抄本，对不上就说明其中一份切歪了——权重错就是总分错，不能静默。
    card_weight_conflicts: list[str] = field(default_factory=list)

    rounds_seen: list[int] = field(default_factory=lambda: [1])
    is_cross_round_regression: bool = False

    #: 这道题来自哪一份题集工作簿（文件名）。多份题集合并评测时用它回答
    #: 「这一行分数是哪个题集的题」——合并之后，题号是连续的，光看题号分不出来。
    source_testset: str = ""
    #: 这道题**还**出现在哪些题集里（文件名）。合并多份题集时，同一道题只跑一次，
    #: 以先出现的那份为准；这里记下其余来源，报告据此回答「去重去掉了什么」。
    #: 空列表 = 只在 ``source_testset`` 那一份里出现过。
    duplicate_in: list[str] = field(default_factory=list)
    #: 被丢下的那几份与本份**实质不一致**的地方，一源一条（``<文件名>：…``）。
    #: 「先出现的那份为准」这条规则本身没问题，但它很容易让人以为两份内容一样——
    #: 而实测三份题集共有的十道题里，有五道的「必有数据工具」或「题面」并不相同：
    #: P（必要工具命中率）的分母因此取决于**书单顺序**。报告第 8 页照这栏落盘。
    duplicate_divergence: list[str] = field(default_factory=list)

    @property
    def is_regression(self) -> bool:
        return self.role.strip() == "回归题"

    @property
    def requires_artifact(self) -> bool:
        return self.artifact_required

    @property
    def efficiency_budget(self) -> dict[str, float | None]:
        return {
            "latency_seconds": self.budget_latency_seconds,
            "tool_calls": self.budget_tool_calls,
            "billable_tokens": self.budget_billable_tokens,
            "retries": self.budget_retries,
        }

    def to_json(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["efficiency_budget"] = self.efficiency_budget
        return payload


# --------------------------------------------------------------------------
# Cell helpers
# --------------------------------------------------------------------------

def _txt(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _rows(workbook, sheet: str) -> list[list[Any]]:
    if sheet not in workbook.sheetnames:
        raise ValueError(f"{sheet!r} not found; sheets are {workbook.sheetnames}")
    return [list(r) for r in workbook[sheet].iter_rows(values_only=True)]


def _header_index(rows: list[list[Any]], *needles: str) -> int:
    """第一行含**任一**给定标题的那一行的下标。

    接受多个标题，是因为同一张表在不同轮次题集里换了栏名：ARCH 第一/二轮与
    Smoke12 写 ``任务ID``，ARCH 第三轮写 ``题号``。写死一个名字，第三轮整本
    读不出题——报出来的却是「找不到表头」，看着像文件坏了，而不是「这里少一个别名」。
    """
    wanted = tuple(needles)
    for index, row in enumerate(rows):
        if any(_txt(cell) in wanted for cell in row):
            return index
    raise ValueError(f"no row contains the header {wanted!r}")


def _column(header: list[str], prefix: str) -> int:
    for index, name in enumerate(header):
        if name == prefix or name.startswith(prefix):
            return index
    return -1


def _column_any(header: list[str], names: Iterable[str]) -> int:
    """按候选名逐个查列（先命中的优先），都没命中返回 -1。"""
    for name in names:
        index = _column(header, name)
        if index >= 0:
            return index
    return -1


def _row_starting(rows: list[list[Any]], prefix: str) -> list[Any] | None:
    """Row whose first non-empty cell starts with ``prefix``."""
    for row in rows:
        first = next((_txt(c) for c in row if _txt(c)), "")
        if first.startswith(prefix):
            return row
    return None


def _value_after(row: list[Any] | None, prefix: str) -> str:
    """First non-empty cell after the label cell of ``row``."""
    if not row:
        return ""
    seen_label = False
    for cell in row:
        text = _txt(cell)
        if not text:
            continue
        if not seen_label:
            seen_label = True
            if text.startswith(prefix):
                continue
        return text
    return ""


def _number(value: Any) -> float | None:
    text = _txt(value).replace(",", "")
    if not text:
        return None
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    return float(match.group()) if match else None


def _pick(mapping: dict[str, str], prefix: str, default: str = "", *aliases: str) -> str:
    """Look a column up by prefix.

    Header cells carry trailing qualifiers (``产物要求（是/否＋类型）``,
    ``Validator必核要素组数（组）``), so an exact-name lookup silently returns
    empty and the field looks absent rather than misnamed.

    ``aliases`` 是同一列在**别的轮次题集**里的标题（ARCH 的 ``任务拓扑`` 就是
    Smoke12 的 ``拓扑``）。不加这层，换题集后这些列会静默读成空——报告的
    「拓扑」「模式」栏整列留白，而没有任何一处报错。
    """
    for candidate in (prefix, *aliases):
        for name, value in mapping.items():
            if name == candidate or name.startswith(candidate):
                return value
    return default


# --------------------------------------------------------------------------
# Sheet readers
# --------------------------------------------------------------------------

def _rows_or_empty(workbook, sheet: str) -> list[list[Any]]:
    """选题集里可能**没有**的那张表时返回空表，而不是抛「找不到 sheet」。"""
    if not sheet or sheet not in workbook.sheetnames:
        return []
    return _rows(workbook, sheet)


def _read_overview(workbook, sheet: str = SHEET_OVERVIEW) -> dict[str, dict[str, str]]:
    rows = _rows(workbook, sheet)
    header_index = _header_index(rows, *TASK_ID_HEADERS)
    header = [_txt(c) for c in rows[header_index]]
    id_column = _column_any(header, TASK_ID_HEADERS)

    def get(row: list[Any], name: str) -> str:
        index = _column(header, name)
        return _txt(row[index]) if 0 <= index < len(row) else ""

    out: dict[str, dict[str, str]] = {}
    for row in rows[header_index + 1:]:
        task_id = _txt(row[id_column]) if 0 <= id_column < len(row) else ""
        # 表头在小表块之间会重复出现；按标题名本身挡掉那一行。
        if not task_id or task_id in TASK_ID_HEADERS:
            continue
        out[task_id] = {name: get(row, name) for name in header if name}
    return out


def _read_technical(workbook, sheet: str = SHEET_TECH) -> dict[str, dict[str, str]]:
    rows = _rows_or_empty(workbook, sheet)
    if not rows:
        return {}
    header_index = _header_index(rows, *TASK_ID_HEADERS)
    header = [_txt(c) for c in rows[header_index]]
    id_column = _column_any(header, TASK_ID_HEADERS)

    def get(row: list[Any], name: str) -> str:
        index = _column(header, name)
        return _txt(row[index]) if 0 <= index < len(row) else ""

    out: dict[str, dict[str, str]] = {}
    for row in rows[header_index + 1:]:
        task_id = _txt(row[id_column]) if 0 <= id_column < len(row) else ""
        # The sheet repeats the header lower down above the glossary block.
        if not task_id or task_id in TASK_ID_HEADERS:
            continue
        out[task_id] = {name: get(row, name) for name in header if name}
    return out


#: 卡片字段在不同轮次的题集里换过标题。键是代码里的字段名（Smoke12 的写法），
#: 值是按优先级排的候选标题。**先精确/前缀命中第一个，再退下一个**——不做
#: 语义猜测，只做同一概念的措辞对齐，且每一对都要能对着卡片原文说明白。
_CARD_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    # ARCH v1.4 的题卡写 ``正式题面``，Smoke12 写 ``完整题面``——同一件事。
    # 顺序即优先级；三个前缀互不包含，命中的一定是那一行本身。
    "完整题面": ("完整正式题面", "完整题面", "正式题面"),
    "交付物": ("交付物", "交付要求"),
    "Gold类型/生成器": ("Gold类型/生成器", "Gold类型与状态"),
    # ARCH 第二轮把核心交付写成 ``应核事实``、第一轮写 ``必须核事实/字段``——都是
    # 「这道题非答不可的东西」，与 Smoke12 的「必须命中/核验」同一件事。
    "必须命中/核验": ("必须命中/核验", "必须完成", "应核事实", "必须核事实/字段"),
    # ARCH 第二轮没有「已采纳Gold」这一行，取而代之的是第五节的 ``事实材料``
    # （测前冻结的事实边界 md）；第一轮只有 ``运行时 Gold 步骤``。
    "已采纳Gold": ("已采纳Gold", "事实材料", "运行时 Gold 步骤"),
    # Smoke12 的「已排除」、ARCH 第一轮的「不应额外强制／覆盖取舍／事实缺失」、
    # 第二轮的「有界/不扣分范围／未知边界」是同一件事的五种写法：前者从"什么不
    # 纳入评分"讲，其余从"不许额外要求什么／哪里保持未知"讲，都进
    # ``judge_rubric.dimensions[].exclusions``。**每一项都要收**（见 field_all）：
    # 同一张卡里「有界范围」与「未知边界」是两条不同的排除条款，取第一条会把
    # 「同一根因不得在多个维度重复扣罚」这类硬约束丢掉。
    "已排除": ("已排除", "不应额外强制", "有界/不扣分范围", "有界与缺失",
               "覆盖取舍", "未知边界", "事实缺失"),
    # ARCH 两轮把 路由／评分卡／交付物 挤在「任务设置」一行里（总览页没有对应列）。
    # 这一项不是给人看的正文，而是 :func:`_parse_task_setup` 的输入。
    "任务设置": ("任务设置",),
}


#: 题卡「一｜」``任务设置`` 行里的键值对。ARCH 两轮把 路由／评分卡／交付物 挤在
#: 同一行，总览页**没有**对应列；第二轮连冒号都省了
#: （``题号 LEG-003　｜　路由 Dynamic　｜　评分卡 ARCH-RESEARCH　｜　必需：DOCX``），
#: 而且第二轮的交付要求分两态——要交的写 ``必需：DOCX``，不要交的写
#: ``非强制：对话文本``。所以冒号写成可选，取值到下一个 ``｜`` 为止，
#: ``非强制`` 也要当成一个键。
_TASK_SETUP_PAIR_RE = re.compile(
    r"(任务ID|题号|路由|模式|评分卡|交付物|产物要求|必需|非强制)\s*[:：]?\s*([^｜|]+)")


def _parse_task_setup(text: str) -> dict[str, str]:
    """解析题卡「一｜」的 ``任务设置`` 行 -> ``路由`` / ``评分卡`` / ``产物要求``。

    这三件事在 ARCH 两轮题集里**只写在题卡这一行**：总览页既没有「指定模式」列，
    也没有「评分卡」列。不从这里补，ARCH 全部题的 ``expected_mode`` 与
    ``scorecard_id`` 都是空串——Direct/Dynamic 判据失效（Codex 不给 Dynamic 题开
    计划模式）、报告的模式与评分卡两栏整列留白，而且**没有一处会报错**。

    ``产物要求`` 归一成 :func:`_delivery` 认的写法——四种原始写法归到同一种：

    * 第一轮 ``交付物：非必需`` -> ``否（文本回答）``；
    * 第一轮 ``交付物：对话Markdown`` -> ``否（Markdown）``（**对话内**交付，
      不产生附件）；
    * 第二轮 ``非强制：对话文本`` -> ``否（对话文本）``（非必交，但有形态偏好）；
    * 第二轮 ``必需：DOCX`` -> ``是（DOCX）``（附件是必交项，缺了要扣交付质量）。
    """
    pairs: dict[str, str] = {}
    for key, value in _TASK_SETUP_PAIR_RE.findall(text or ""):
        pairs.setdefault(key, value.strip())

    out: dict[str, str] = {}
    mode = pairs.get("路由") or pairs.get("模式") or ""
    if mode:
        out["路由"] = mode
    card = pairs.get("评分卡") or ""
    if card:
        out["评分卡"] = card

    # 四个键是同一件事的四种写法，只取最先出现的那一个。
    for key in ("产物要求", "交付物", "必需", "非强制"):
        raw = (pairs.get(key) or "").strip()
        if not raw:
            continue
        # 「对话Markdown」（第一轮）与「非强制：Markdown」（第二轮）说的是同一件事：
        # **在对话里交**，不产生附件。漏判这一条，V22-015 会被判成必交产物——每道
        # 题多挂一条假的 ``HG_ARTIFACT_MISSING``（P1 候选），效率预算也多算 0.5 个
        # 产物因子。带「对话」前缀的写法目前只有这一类；将来出现「对话＋DOCX」这种
        # 混合写法要另加规则，不能靠这一个前缀。
        in_conversation = raw.startswith("对话")
        optional = (
            key == "非强制" or in_conversation or raw.startswith(("非", "否", "无"))
        )
        if optional:
            # 「非必需」「非强制」是**是否必交**的判断词，不是交付形态；当成形态
            # 塞进产物要求，报告会拿它当文件类型用。
            media = "" if raw in {"非必需", "非强制", "否", "无", "不需要"} else raw
            if in_conversation:
                # 「对话Markdown」-> 「Markdown」：留下形态，去掉交付渠道。
                media = media[2:]
            out["产物要求"] = f"否（{media or '文本回答'}）"
        elif raw in {"是", "必需", "需要"}:
            out["产物要求"] = "是（交付物）"
        else:
            out["产物要求"] = f"是（{raw}）"
        break
    return out


def _read_card(workbook, sheet: str) -> dict[str, str]:
    """Pull the free-text fields a card carries."""
    rows = _rows(workbook, sheet)

    def row_text(prefix: str) -> str:
        return _value_after(_row_starting(rows, prefix), prefix)

    def field(name: str) -> str:
        for label in _CARD_FIELD_ALIASES.get(name, (name,)):
            text = row_text(label)
            if text:
                return text
        return ""

    def field_all(name: str) -> str:
        """把这个概念的**每一条**候选标题都收进来，按 ``；`` 串起来。

        「已排除」这类条款在一张卡里可能写两三处（ARCH 第二轮的「有界/不扣分
        范围」与「未知边界」、第一轮的「覆盖取舍」与「事实缺失」），彼此是**并列
        追加**而不是互相替代——只取第一条会把「同一根因不得在多个维度重复扣罚」
        这类硬约束丢掉，而丢掉的排除条款在报告里看不出来。
        """
        parts: list[str] = []
        for label in _CARD_FIELD_ALIASES.get(name, (name,)):
            text = row_text(label)
            if text and text not in parts:
                parts.append(text)
        return "；".join(parts)

    fields = {
        "完整题面": field("完整题面"),
        "设置目的": row_text("设置目的"),
        "核心测试点": row_text("核心测试点"),
        "交付物": field("交付物"),
        "本题HardGate": row_text("本题HardGate"),
        "通用HardGate": row_text("通用HardGate"),
        "Gold类型/生成器": field("Gold类型/生成器"),
        "已采纳Gold": field("已采纳Gold"),
        "任务设置": field("任务设置"),
        "Fixture/产物": row_text("Fixture/产物"),
        "冻结预算": row_text("冻结预算"),
        "Validator必核要素": row_text("Validator必核要素"),
        "参考资产类型": row_text("参考资产类型"),
        "必须命中/核验": field("必须命中/核验"),
        # 「六｜技术执行要求」段里的工具格。新版题集（Smoke12 v1.4 起）把
        # 「指定模式 / 预期能力路径 / 参考工具（非强制）」三件事写进同一格，
        # **必有数据工具的权威落点就在这里**；旧版题集把工具单列成
        # 「03_12题技术指标／参考工具（非强制）」一列，两种都要认。
        "模式/能力路径/工具参考": field("模式/能力路径/工具参考"),
        # 「四｜Gold、Fixture与两轮事实沉淀」段内的小节，位置固定在「待确认」之后、
        # 「Fixture/产物」之前，每卡恰好一条 ``•`` 项。**这是本题专属的排除项**
        # （"把任一时点价格设为36卡统一固定答案"这类只对这一题成立），
        # 与 ``layers.MetricDef.not_evaluated`` 那种维度级通用口径不是一回事。
        "已排除": field_all("已排除"),
    }
    return fields


#: 卡片页里的维度名 -> ``config.DIMENSIONS`` 的键。卡片用「证据质量」「交付质量」，
#: 代码用「证据」「交付物」；这是**同一概念的两种写法**，不是两个维度。
#: 映射缺项会让一致性校验把「措辞不同」误报成「维度缺失」，所以这里必须显式列全。
CARD_DIMENSION_ALIASES: dict[str, str] = {
    "正确性": "correctness",
    "覆盖": "coverage",
    "覆盖度": "coverage",
    "证据": "evidence",
    "证据质量": "evidence",
    "研究": "research_quality",
    "研究质量": "research_quality",
    "交付": "deliverable",
    "交付物": "deliverable",
    "交付质量": "deliverable",
    "多轮": "multi_turn",
    "多轮交互": "multi_turn",
    "研究分析": "research_quality",
    "功能路径": "functional_path",
    "路径": "functional_path",
    "失败恢复": "failure_recovery",
    "恢复": "failure_recovery",
    "效率": "efficiency",
    "执行效率": "efficiency",
}


def _tech_dimension_weights(tech: dict[str, str]) -> dict[str, int]:
    """``03_…技术指标`` 页的九个权重列 -> ``{维度键: 权重}``。

    ARCH 两轮把签收版九维权重**另抄了一份**到 03 页的九个数值列里（``正确性 40``、
    ``覆盖度 15``…），紧挨着一个「权重合计」；Smoke12 的 03 页没有这几列——它的
    权重只写在题卡「二｜本题专属评分标准」的表里。

    列名两轮之间换过写法（``覆盖度/覆盖``、``研究分析/研究``、``交付物/交付``、
    ``功能路径/路径``、``失败恢复/恢复``、``执行效率/效率``），所以同样过
    :data:`CARD_DIMENSION_ALIASES` 归一，而不是再抄一份列名表。

    只在**维度够多且合计正好 100** 时才认：少一列就说明这张表不是一套完整权重，
    拼出来的分母是错的，宁可不返回。
    """
    weights: dict[str, int] = {}
    for name, raw in tech.items():
        key = CARD_DIMENSION_ALIASES.get(_txt(name))
        if key is None or key in weights:
            continue
        value = _number(raw)
        if value is None:
            continue
        weights[key] = int(value)
    # 九维里 SMOKE12 只用其中 7–9 项；门槛取 5 是为了挡住「只切到两三个数」的
    # 情况，同时又容得下第三轮可能出现的更短权重表。
    if len(weights) < 5 or sum(weights.values()) != 100:
        return {}
    return weights


def _weight_conflicts(dimensions: dict[str, Any], tech: dict[str, str]) -> list[str]:
    """题卡「二｜」表的权重 vs 03 页九列，逐维对账，返回要落进报告说明的差异。

    为什么必须对：ARCH 的题卡权重是**散文**（``正确性 40%　｜　覆盖度 15%…``），
    靠正则切；切歪了（少一项、认错名字）不会抛错，只会静默给出一个错的权重表，
    而权重错就是总分错。03 页那份是九个独立数值列，正好是这条散文的独立复核。
    两份都在、且逐项对得上时返回空——那才叫「兼容好了」。
    """
    weights = _tech_dimension_weights(tech)
    if not weights or not dimensions:
        return []
    notes: list[str] = []
    for key, spec in sorted(dimensions.items()):
        if key not in weights:
            continue
        card_weight = spec.get("weight")
        if card_weight is None or int(card_weight) != int(weights[key]):
            label = spec.get("card_name") or key
            notes.append(
                f"权重对账：{label} 卡片页 {card_weight}，03 技术指标页 {weights[key]}"
                "——两处同源，暂取卡片页，需人工确认。"
            )
    for key in sorted(set(weights) - set(dimensions)):
        notes.append(
            f"权重对账：03 技术指标页给了 {key}（{weights[key]}），卡片页没有这一维，"
            "需人工确认。"
        )
    return notes


def _expected_mode(meta: dict[str, str], tech: dict[str, str],
                   setup: dict[str, str], sheets: dict[str, str]) -> tuple[str, str]:
    """Direct/Dynamic 的三个落点，返回 ``(值, 出处)``。

    同一件事在这三份题集里换了地方也换了列名：

    * 总览页 ``模式``（Smoke12）／``路由``（ARCH 两轮）；
    * ``03_…技术指标`` 页 ``模式``（Smoke12）／``路由``（ARCH 两轮）；
    * 题卡「一｜」的 ``任务设置`` 行（ARCH 两轮唯一必有的落点）。

    出处跟着一起返回：过程合同里那条 ``expected_mode.source`` 要指向**真正被读到
    的那一格**；写死一个来源，事后回查就会翻错表。取不到就返回空串——不要拿
    ``Direct`` 当默认值，那会把「资产没写」伪装成「资产写了 Direct」。
    """
    candidates = (
        (meta.get("模式"), f"{sheets.get('overview', '')}／模式"),
        (meta.get("路由"), f"{sheets.get('overview', '')}／路由"),
        # ARCH 第三轮的总览页把这一列叫 ``预期路由``。
        (meta.get("预期路由"), f"{sheets.get('overview', '')}／预期路由"),
        (_pick(tech, "模式"), f"{sheets.get('tech', '')}／模式"),
        (_pick(tech, "路由"), f"{sheets.get('tech', '')}／路由"),
        (setup.get("路由"), "题卡 一｜任务设置／路由"),
    )
    for value, origin in candidates:
        text = _txt(value)
        if text:
            return text, origin
    return "", ""


#: 卡片页分节标题（``二｜本题专属评分标准`` 之类）。
_CARD_SECTION_RE = re.compile(r"^[一二三四五六七八九十]+｜")

#: 卡片评分表里**不是维度**的行（合计、说明）。它们出现在「维度」列，但既没有
#: 权重也没有档位；按维度解析会凭空造出一个叫「权重合计」的维度。
_CARD_SUMMARY_RE = re.compile(r"^(权重合计|合计|总计|说明|备注)")


#: 「九维权重」散文行里的一项：``正确性 40%``。ARCH 卡片把九个权重写成一行
#: （``正确性 40%　｜　覆盖度 15%　｜　…``），没有表头也没有档位列，所以另走
#: :func:`_read_prose_weights`。这里只认「中文名＋百分数」这一种写法。
_CARD_WEIGHT_PAIR_RE = re.compile(r"([一-龥]{2,8})\s*(\d{1,3})\s*%")


def read_card_scoring_table(workbook, sheet: str) -> dict[str, Any]:
    """卡片页的评分口径。两种版式都认，**表格优先**。

    1. 「二｜」段里的评分表（Smoke12 的 ``维度|权重|归属|分档|本题判别标准``、
       ARCH 的 ``维度|权重(%)|判断归属|5分…0分``）——见 :func:`_read_scoring_table`；
    2. 「九维权重」散文行——ARCH 卡片（第一轮 v1.4 / 第二轮 v1.0）没有评分表，
       九个权重挤在一行写，见 :func:`_read_prose_weights`。

    表格一行维度都解析不出来时才退回散文行；散文行只给权重、没有档位、也没有
    判断归属，缺的那两项就如实留空（档位由
    :func:`compile_rubrics._merge_card_anchors` 按卡片其余段落补齐）。**这不是"猜"**：
    两份资产在权重上本来就一致，退回只是把同一件事的另一种抄法读进来。
    """
    rows = _rows(workbook, sheet)
    parsed = _read_scoring_table(rows)
    if parsed.get("dimensions"):
        return parsed
    return _read_prose_weights(rows) or parsed


def _read_scoring_table(rows: list[list[Any]]) -> dict[str, Any]:
    """Parse a card's ``二｜本题专属评分标准`` block.

    Returns ``{"dimensions": {key: {...}}, "unknown_names": [...]}`` where each
    dimension carries the card's own weight / ownership label / band texts.

    Layout (verified across all 12 cards): a header row 维度|权重|归属|分档|本题判别标准,
    then per-dimension a row with the Chinese name + weight + ownership + the
    band-5 cell, followed by continuation rows whose 分档 cell holds 4/3/2/1/0.
    Non-core dimensions are folded into a sentence and appear as
    ``交付质量 10%``-style rows without a band column.
    """
    # Locate the section, then the header row inside it.
    start = None
    for index, row in enumerate(rows):
        first = next((_txt(c) for c in row if _txt(c)), "")
        if first.startswith("二｜"):
            start = index
            break
    if start is None:
        return {"dimensions": {}, "unknown_names": [], "section_found": False}

    end = len(rows)
    for index in range(start + 1, len(rows)):
        first = next((_txt(c) for c in rows[index] if _txt(c)), "")
        if _CARD_SECTION_RE.match(first):
            end = index
            break

    block = rows[start + 1:end]
    header_at = None
    for index, row in enumerate(block):
        cells = [_txt(c) for c in row]
        # 权重列在 Smoke12 叫 ``权重``、在 ARCH 叫 ``权重(%)``——按前缀匹配，
        # 否则 ARCH 卡片的表头认不出来，整张评分表静默解析成空。
        if "维度" in cells and any(cell.startswith("权重") for cell in cells):
            header_at = index
            break
    if header_at is None:
        return {"dimensions": {}, "unknown_names": [], "section_found": True}

    def col(row: list[Any], name: str) -> str:
        """Value in the header-labelled column ``name`` of this row."""
        cells = [_txt(c) for c in row]
        if name not in cells:
            return ""
        idx = cells.index(name)
        return _txt(row[idx + 1]) if idx + 1 < len(row) else ""

    # Column positions come from the header row: 维度 / 权重 / 归属 / 分档 /
    # 本题判别标准.  Looking them up per-row does not work -- a dimension row
    # only carries values, the labels live in the header.
    header_cells = [_txt(c) for c in block[header_at]]

    def head_col(name: str) -> int:
        return header_cells.index(name) if name in header_cells else -1

    c_weight, c_owner, c_band = head_col("权重"), head_col("归属"), head_col("分档")
    c_judge = head_col("本题判别标准")

    def at(row: list[Any], index: int) -> str:
        return _txt(row[index]) if 0 <= index < len(row) else ""

    # ---- ARCH 布局：一行一个维度，档位是**列**不是行 ----------------------
    # 表头 ``维度|权重(%)|判断归属|5分（解释）|…|0分（解释）|检查/证据|…``，
    # 与 Smoke12 的 ``维度|权重|归属|分档|本题判别标准``（一维多行）不同。
    # 两种布局都从同一份「二｜」段解析，靠表头里有没有 ``N分`` 列来分流；
    # 分流放在这里而不是新开一个函数，是为了让「卡片是真身」这条口径只有一处。
    wide_bands = {
        int(match.group(1)): index
        for index, cell in enumerate(header_cells)
        if (match := re.match(r"^([0-5])\s*分", cell))
    }
    if wide_bands and c_band < 0:
        c_weight_wide = next(
            (i for i, cell in enumerate(header_cells) if cell.startswith("权重")), -1)
        c_owner_wide = next(
            (i for i, cell in enumerate(header_cells)
             if cell.startswith("判断归属") or cell == "归属"), -1)
        wide_dimensions: dict[str, Any] = {}
        wide_unknown: list[str] = []
        for row in block[header_at + 1:]:
            first = _txt(row[0]) if row else ""
            if not first or first == "维度" or _CARD_SUMMARY_RE.match(first):
                continue
            # 档位表里每一行都必须带纯数字权重；权重列不是数字说明这张子表已经
            # 结束（ARCH 卡片的「HardGate速查」子表就接在它后面，列语义完全不同，
            # 照单收下会把规则 ID 记成"认不出的维度"）。
            if not re.fullmatch(r"\d+", at(row, c_weight_wide).strip()):
                if wide_dimensions:
                    break
                continue
            key = CARD_DIMENSION_ALIASES.get(first)
            if key is None:
                wide_unknown.append(first)
                continue
            wide_dimensions[key] = {
                "weight": int(re.sub(r"\D", "", at(row, c_weight_wide)) or 0),
                "ownership_label": at(row, c_owner_wide),
                "bands": {str(band): at(row, index)
                          for band, index in wide_bands.items() if at(row, index)},
                "folded": False,
                "card_name": first,
            }
        return {"dimensions": wide_dimensions, "unknown_names": wide_unknown,
                "section_found": True}

    dimensions: dict[str, Any] = {}
    unknown: list[str] = []
    current: str | None = None
    for row in block[header_at + 1:]:
        first = _txt(row[0]) if row else ""
        band = at(row, c_band).strip()

        # Folded non-core row: ``交付质量 10%`` in the first cell, band in col 2.
        folded = re.match(r"^([一-龥]+)\s*(\d+)\s*%$", first)
        if folded:
            name, weight = folded.group(1), int(folded.group(2))
            key = CARD_DIMENSION_ALIASES.get(name)
            if key is None:
                unknown.append(name)
            elif key not in dimensions:
                dimensions[key] = {
                    "weight": weight, "bands": {},
                    "folded": True, "card_name": name, "ownership_label": "",
                }
            continue

        # New dimension row.  **Must be tested before the continuation-row
        # check**: a dimension's opening row carries its 5-band in the 分档
        # column too (``覆盖度 | 15 | 混合 | 5 | …``), so testing the band first
        # swallows every dimension after the first as a band of its predecessor.
        if first and "非核心维度" not in first and first != "维度":
            key = CARD_DIMENSION_ALIASES.get(first)
            if key is not None:
                text5 = at(row, c_judge) or next(
                    (t for t in (_txt(c) for c in row[c_band + 1:]) if t), ""
                )
                dimensions[key] = {
                    "weight": int(re.sub(r"\D", "", at(row, c_weight)) or 0),
                    "ownership_label": at(row, c_owner),
                    "bands": {},
                    "folded": False,
                    "card_name": first,
                }
                current = key
                if text5:
                    dimensions[key]["bands"][band or "5"] = text5
                continue
            if not folded:
                unknown.append(first)
                continue

        # Continuation band row: the 分档 column holds "5"/"4"/…, judgement text
        # is the 本题判别标准 column (falling back to the first non-empty tail).
        if current and re.fullmatch(r"[0-5]", band):
            text = at(row, c_judge) or next(
                (t for t in (_txt(c) for c in row[c_band + 1:]) if t), ""
            )
            if text:
                dimensions[current]["bands"][band] = text
            continue
    return {"dimensions": dimensions, "unknown_names": unknown, "section_found": True}


def _read_prose_weights(rows: list[list[Any]]) -> dict[str, Any] | None:
    """ARCH 卡片的「九维权重」散文行 -> 维度权重表。

    行形如 ``正确性 40%　｜　覆盖度 15%　｜　…``（九项，合计 100）。它能给的只有
    **权重**：没有档位、没有判断归属，所以那两项留空——缺就是缺，不拿别的题集的
    档位来填。认不出的名字进 ``unknown_names``（照旧由 compile 层报警）；一项都
    认不出就返回 ``None``，让调用方保留「表格版也解析不出来」的原结论。
    """
    for row in rows:
        for cell in row:
            text = _txt(cell)
            # 卡片里提到「正确性」「%」的行不止这一条（HardGate 段就有），
            # 所以再要求「至少五对『名字+百分数』」——只有权重行过得去这道槛。
            if "正确性" not in text or "%" not in text:
                continue
            pairs = _CARD_WEIGHT_PAIR_RE.findall(text)
            if len(pairs) < 5:
                continue
            dimensions: dict[str, Any] = {}
            unknown: list[str] = []
            for name, weight in pairs:
                key = CARD_DIMENSION_ALIASES.get(name)
                if key is None:
                    unknown.append(name)
                    continue
                # 同一维度重复出现时以**先出现**的为准（一行里不该有重复，
                # 真重复了说明这行的写法不标准，别让后一个把前一个顶掉）。
                dimensions.setdefault(key, {
                    "weight": int(weight),
                    "ownership_label": "",
                    "bands": {},
                    "folded": False,
                    "card_name": name,
                })
            if dimensions:
                return {"dimensions": dimensions, "unknown_names": unknown,
                        "section_found": True, "layout": "prose_weights"}
    return None



def _card_sheets(workbook) -> dict[str, str]:
    out: dict[str, str] = {}
    for name in workbook.sheetnames:
        match = CARD_RE.match(name)
        if match:
            out[match.group("task_id")] = name
    return out


# --------------------------------------------------------------------------
# Assembly
# --------------------------------------------------------------------------

#: 必有数据工具的兜底出处，逐字写进过程合同，事后能回答「P 的分母按资产哪一格算的」。
#: 主出处（03 技术指标页的参考工具列）的字符串在读取时按**实际表名+列名**拼出来，
#: 因为那一列在三份题集里叫三个名字、表名也换了（12题/30题）。
CARD_TOOL_SOURCE = "各题卡 六｜技术执行要求／模式/能力路径/工具参考"


def _reference_tools(card: dict[str, str], tech: dict[str, str],
                     tech_column: str = "", tech_sheet: str = "") -> tuple[str, str]:
    """这道题的**必有数据工具**原文 + 它的出处。

    两个落点，按可信度排序：

    1. ``03_…技术指标`` 页的参考工具列——**这是主口径**。三种列名都认：

       * ``参考工具（非强制）``（Smoke12 12 题）；
       * ``参考工具（非强制总规则）``（ARCH 第一轮 30 题 v1.4）；
       * ``参考工具``（ARCH 第二轮 30 题 v1.0）。

       :func:`_pick` 按前缀命中，所以三种写法不用各写一条规则。
    2. 题卡的「六｜技术执行要求」→「模式/能力路径/工具参考」那一格。这是**兜底**：
       03 页没有参考工具列（或该题那格为空）时才用，取法与内容同 03 页那一列
       （含能力说明与「历史别名」声明，由 :func:`tool_matching.extract_reference_cell`
       切出工具段）。

    卡片那一格是整句（``指定模式=…；预期能力路径=…。参考工具（非强制）：…``），
    所以先交给 :func:`tool_matching.extract_reference_cell` 切出工具段再存进
    ``Question.reference_tools``——下游 ``parse_required_tools`` 只认工具段。

    两个落点都没有（如 ARCH 轮次的工作簿）时返回空串：那种情况下 P 没有权威分母，
    合同层把 ``required_tools`` 记成受阻项、P 记 UNKNOWN，**不折 0**。
    """
    from eval_suite.layer2 import tool_matching as TM

    tech_tools = str(tech.get(tech_column) or "").strip() if tech_column else ""
    if tech_tools:
        return tech_tools, (f"{tech_sheet}／{tech_column}" if tech_sheet else tech_column)
    card_tools = TM.extract_reference_cell(str(card.get("模式/能力路径/工具参考") or ""))
    if card_tools:
        return card_tools, CARD_TOOL_SOURCE
    return "", ""


def _delivery(artifact_spec: str) -> tuple[bool, str, str]:
    """``产物要求`` cell -> (required, format, content form)."""
    text = artifact_spec.strip()
    required = text.startswith("是")
    inner = text
    if "（" in text and "）" in text:
        inner = text[text.index("（") + 1: text.rindex("）")]
    inner = inner.replace("否", "").strip() or "文本回答"
    if not required:
        return False, "对话文本", inner
    return True, inner, inner


#: ``交付物：必需`` 只说了「要交」，没说交什么；类型写在题面里
#: （ARCH 第一轮的 ``…并附XLSX明细，列示报告期…``／``…并附一页PPTX交付物``）。
#: 这份正则就是去题面里把那个词捞回来。
_ARTIFACT_TOKEN_RE = re.compile(
    r"(DOCX|XLSX|XLSM|PPTX|PDF|CSV|Markdown|HTML|PNG/SVG|PNG|SVG)", re.IGNORECASE)

#: 归一化的正式写法，键与 ``layer1.validators._EXTENSION_ALIASES`` 对齐——
#: 对不上的话产物校验会拿到一个查不到扩展名的格式名，等于放弃格式检查。
_ARTIFACT_TOKEN_CANON = {
    "docx": "DOCX", "xlsx": "XLSX", "xlsm": "XLSX", "pptx": "PPTX", "pdf": "PDF",
    "csv": "CSV", "markdown": "Markdown", "md": "Markdown", "html": "HTML",
    "png/svg": "PNG/SVG", "png": "PNG", "svg": "PNG/SVG",
}

#: 只表明「必交」但不带类型的写法。它们是判断词，不是格式名。
_PLACEHOLDER_FORMATS = {"交付物", "文件", "文本回答", "是", "必需"}


def _format_from_query(query: str) -> str:
    """题面里出现的第一个交付格式词（``XLSX`` / ``PPTX`` / ``DOCX`` …）。

    只用于**已判定为必交产物**的题：题面没写格式时返回空串，调用方保留原样，
    不猜。猜错的后果是产物校验按错的扩展名判不合格。
    """
    match = _ARTIFACT_TOKEN_RE.search(query or "")
    if not match:
        return ""
    return _ARTIFACT_TOKEN_CANON.get(match.group(1).lower(), "")


def _suite_label(workbook, sheet: str) -> str:
    """总览页首行标题（``Smoke12｜12题资产总览``）里 ``｜`` 左边那截，作题集标签。

    取不到就留空，不用 ``Smoke12-ARCH-Core`` 这类写死的字符串去假装——标签错的
    报告比标签空的报告更难发现。
    """
    try:
        rows = _rows(workbook, sheet)
    except ValueError:
        return ""
    first = next((_txt(c) for c in (rows[0] if rows else []) if _txt(c)), "")
    return (first.split("｜")[0].strip() or first) if first else ""


def read_questions(workbook_path: Path) -> list[Question]:
    workbook = load_workbook(workbook_path, read_only=True, data_only=True)
    sheets = resolve_sheets(workbook.sheetnames)
    overview = _read_overview(workbook, sheets["overview"])
    technical = _read_technical(workbook, sheets["tech"])
    suite_label = _suite_label(workbook, sheets["overview"])
    cards = _card_sheets(workbook)

    questions: list[Question] = []
    for task_id, meta in overview.items():
        card_sheet = cards.get(task_id, "")
        card = _read_card(workbook, card_sheet) if card_sheet else {}
        tech = technical.get(task_id, {})
        # ARCH 两轮把 路由／评分卡／交付物 写在题卡「一｜」的「任务设置」一行，总览页
        # 没有对应列；Smoke12 反过来。两条路都取，按「总览页优先、题卡兜底」合并。
        setup = _parse_task_setup(card.get("任务设置", ""))

        # 总览页这一列在三轮里叫 ``产物要求``（Smoke12）／缺列但题卡有（ARCH
        # 第一/二轮）／``交付形式``（ARCH 第三轮）。三处都取，总览页优先。
        artifact_spec = (
            _pick(meta, "产物要求", "", "交付形式")
            or setup.get("产物要求", "")
        )
        artifact_required, primary_format, content_form = _delivery(artifact_spec)

        expected_mode, expected_mode_source = _expected_mode(meta, tech, setup, sheets)

        # 「评分卡」在 Smoke12 的总览页叫 ``ARCH评分卡``，ARCH 两轮叫 ``评分卡``，
        # 题卡「任务设置」行里还有一份缩写。逐字取，不做前缀模糊——ARCH 第一轮
        # 总览页同时有「评分卡」和「评分侧参考工具」两列，前缀命中会读成工具列。
        scorecard_raw = (
            meta.get("ARCH评分卡") or meta.get("评分卡") or setup.get("评分卡", "")
        )
        scorecard_match = SCORECARD_RE.search(scorecard_raw)
        scorecard_id = scorecard_match.group(1) if scorecard_match else ""

        fixture = _pick(tech, "固定Fixture")

        # 卡片页的「二｜本题专属评分标准」——评测标准的真身。解析失败不抛错，
        # 但会把缺口留给 compile 层报警（见 question.card_dimensions 的说明）。
        scoring = (
            read_card_scoring_table(workbook, card_sheet)
            if card_sheet else {"dimensions": {}, "unknown_names": []}
        )

        # The card is authoritative for the question text; the frozen task.json
        # is the fallback, and the overview label the last resort.
        query = (
            card.get("完整题面")
            or _pick(meta, "题面简称", "", "题面", "正式题面")
        ).strip()

        if artifact_required:
            # 格式名必须能对上 ``validators._EXTENSION_ALIASES`` 的键，否则产物校验
            # 直接跳过扩展名比对。题卡写成「XLSX完整明细」「对话Markdown」这类短语的，
            # 从短语里抠出格式词；只写「交付物：必需」的（ARCH 第一轮），去题面里找。
            # 都找不到就保持原样——``artifact_integrity`` 拿不到扩展名只是跳过格式
            # 检查，不会误判；凭空猜一个扩展名才会误判。
            canonical = _format_from_query(primary_format) or _format_from_query(query)
            if canonical:
                primary_format = canonical
                if not _format_from_query(artifact_spec):
                    # 产物要求那一格只写了「必需」，把它补成可读的「是（XLSX）」；
                    # 已经写了类型的（「是（XLSX完整明细）」）原样保留，那是资产原话。
                    artifact_spec = f"是（{canonical}）"
                    # ``content_form`` 是从产物要求那一格里抄的，补了类型就一起补，
                    # 否则报告里会出现「交付 DOCX、内容形态=交付物」这种自相矛盾。
                    content_form = canonical

        groups_text = _pick(tech, "Validator必核要素组数")
        groups_match = re.search(r"(\d+)\s*组", groups_text)

        # 03 页参考工具列在不同题集里叫三个名字（见 ``_reference_tools``），
        # 表名也从 ``03_12题技术指标`` 换成 ``03_30题技术指标``。按**实际命中**
        # 的列名与表名拼出处，别写死一个——写死的来源在产物里查不回原文。
        tech_tool_column = next(
            # ``参考工具（…）``（Smoke12/ARCH 第一、二轮）与 ``评分侧参考工具``
            # （ARCH 第三轮）是同一列。按「含『参考工具』」命中，两种写法都收。
            (name for name in tech
             if name.startswith("参考工具") or "参考工具" in name), "")
        reference_tools, reference_tools_source = _reference_tools(
            card, tech, tech_tool_column, sheets["tech"])

        questions.append(Question(
            task_id=task_id,
            round_index=1,
            round_sheet=sheets["overview"],
            # 题序：``顺序``（Smoke12/ARCH 第一、二轮）／``序号``（ARCH 第三轮）。
            seq_in_round=int(_number(_pick(meta, "顺序", "", "序号"))
                             or len(questions) + 1),
            query=query,
            role="核心题",
            original_suite=suite_label,
            original_visibility="controlled",
            task_type=meta.get("任务类型", ""),
            topology=_pick(meta, "拓扑", "", "任务拓扑"),
            expected_mode=expected_mode,
            expected_mode_source=expected_mode_source,
            difficulty=_pick(meta, "复杂度"),
            legacy_deliverable=card.get("交付物", ""),
            output_channel="文件附件" if artifact_required else "对话内",
            primary_format=primary_format,
            content_form=content_form,
            artifact_required=artifact_required,
            # ARCH 第二轮把这一列叫 ``Gold 生成``、第一轮叫 ``Gold 类型``，且都放在
            # 03 技术指标页而不是总览页；Smoke12 在总览页叫 ``Gold类型``。
            gold_status=(
                meta.get("Gold类型")
                or meta.get("Gold 类型")
                or meta.get("Gold 生成")
                or meta.get("运行时 Gold 依据")
                or _pick(tech, "Gold 类型")
                or _pick(tech, "Gold 生成")
                or _pick(tech, "运行时 Gold 依据")
                or ""
            ),
            inclusion_reason=meta.get("设置目的", ""),
            risk_hint=_pick(tech, "技术风险"),
            scorecard_id=scorecard_id,
            artifact_spec=artifact_spec,
            fixture_required=fixture.startswith("是"),
            efficiency_comparable=_pick(tech, "效率可比"),
            validator_group_count=int(groups_match.group(1)) if groups_match else 0,
            hardgate_count=int(_number(meta.get("专属HG数（条）")) or 0),
            budget_latency_seconds=_number(_pick(tech, "时延预算")),
            budget_tool_calls=_number(_pick(tech, "工具调用预算")),
            budget_billable_tokens=_number(_pick(tech, "Token预算")),
            budget_retries=_number(_pick(tech, "重试预算")),
            # ARCH 第一轮叫「预期能力/核查用途」、第二轮叫「取数用途」，都是同一列。
            capability_path=_pick(
                tech, "预期能力路径", "", "预期能力/核查用途", "取数用途"),
            reference_tools=reference_tools,
            reference_tools_source=reference_tools_source,
            trace_requirement=_pick(tech, "Trace要求"),
            hardgate_text=" / ".join(
                part for part in (card.get("本题HardGate", ""), card.get("通用HardGate", ""))
                if part
            ),
            must_hit_text=card.get("必须命中/核验", ""),
            gold_evidence=card.get("已采纳Gold", ""),
            validator_elements=card.get("Validator必核要素", ""),
            frozen_query=_pick(meta, "题面简称"),
            excluded_scope=card.get("已排除", ""),
            card_dimensions=scoring.get("dimensions") or {},
            card_unknown_dimensions=scoring.get("unknown_names") or [],
            card_weight_conflicts=_weight_conflicts(
                scoring.get("dimensions") or {}, tech),
        ))

    questions.sort(key=lambda q: q.seq_in_round)
    return questions


def _normalise_paths(path: Any) -> list[Path]:
    """把「一份/多份题集」的写法归一成路径列表。

    ``None`` 表示用配置里的那份（可能是多份）；字符串/Path 按单份；列表或
    逗号/分号串按多份。分隔符与 ``config._split_paths`` 同口径。
    """
    if path is None:
        from eval_suite.core import config

        return list(config.TEST_SET_XLSX_LIST)
    items = [path] if isinstance(path, (str, Path)) else list(path)
    out: list[Path] = []
    for item in items:
        for piece in re.split(r"[;,]", str(item)):
            text = piece.strip()
            if text:
                out.append(Path(text))
    if not out:
        return _normalise_paths(None)
    return out


def _compact(text: Any) -> str:
    """去掉全部空白后的正文；用来问「两本书里这是不是同一句话」。"""
    return re.sub(r"\s+", "", str(text or ""))


def _required_tool_names(raw: Any) -> list[str]:
    """必有数据工具的规范名（P 的分母），排序后便于比对。"""
    from eval_suite.layer2 import tool_matching as TM

    return sorted(TM.parse_required_tools(raw)["required"])


def _duplicate_divergence(kept: Question, other: Question) -> str:
    """同一任务ID 在两份题集里差在哪；空串 = 只差措辞，实质一致。

    只比**进得去产物的三项**：题面、九维权重、必有数据工具。零权重维度写不写、
    空列怎么留白这类措辞差异不算——把噪声全标红，真正的分歧反而会被淹掉。
    """
    diffs: list[str] = []
    if _compact(kept.query) != _compact(other.query):
        diffs.append("题面")
    kept_weights = {name: entry.get("weight")
                    for name, entry in (kept.card_dimensions or {}).items()
                    if entry.get("weight")}
    other_weights = {name: entry.get("weight")
                     for name, entry in (other.card_dimensions or {}).items()
                     if entry.get("weight")}
    if kept_weights != other_weights:
        diffs.append("维度权重")
    kept_tools = _required_tool_names(kept.reference_tools)
    other_tools = _required_tool_names(other.reference_tools)
    if kept_tools != other_tools:
        diffs.append(f"必有数据工具（本份 {'、'.join(kept_tools) or '无'} ↔ "
                     f"该份 {'、'.join(other_tools) or '无'}）")
    return "、".join(diffs)


def renumber(questions: Sequence[Question]) -> list[Question]:
    """把题号（``seq_in_round``）重排成 1..N 的连续序列，返回同一批对象。

    为什么每取一次子集都要重排：下游一概按「在这一批题序里的**位置**」办事——
    同步模式用 ``--only <位置>`` 一题一进程发出去、跑批脚本按位置给轨迹打序号、
    ``qNN`` 分片按位置命名、评测再拿轨迹序号回查 ``seq_in_round``。只要
    ``seq_in_round`` 与位置不一致（合并多份题集、``--select`` 点名、随机抽样），
    轨迹就会挂到**另一道**题上，而报告照样出分、排名照样算得出来，不抛异常。
    所以重排不是美化，是这条链路的正确性前提。
    """
    for position, question in enumerate(questions, start=1):
        question.seq_in_round = position
    return list(questions)


def load_questions(path: Any = None) -> list[Question]:
    """读取**一份或多份**题集，合并成一条题序。

    多份时按给定顺序拼接，并把题号（``seq_in_round``）重排成一条连续序列。
    下游的派发、runner 的 ``--only``、``qNN`` 文件命名、报告行号全部按这个序号
    走，所以重排之后「多份题集」与「一份大題集」在下游完全一样——一个批次目录、
    一套 trace 工作簿、一套总分排名。

    **同一道题在多份题集里出现时只跑一次**，以先出现的那份为准，其余来源记进
    ``Question.duplicate_in``。任务是按 ``task_id`` 对号入座的（报告行、过程合同、
    动态 Gold 都是），允许它出现两次会让后一份把前一份顶掉，而排名照样算得出来；
    所以这里去重。去重**不静默**：去掉了哪些题、来自哪几份，都写进报告第 8 页。
    """
    paths = _normalise_paths(path)
    merged: list[Question] = []
    seen: dict[str, Question] = {}
    for source in paths:
        if not source.is_file():
            raise FileNotFoundError(f"test set workbook not found: {source}")
        for question in read_questions(source):
            first = seen.get(question.task_id)
            if first is not None:
                # 同一份题集被传了两次时，这条痕照留：两个字段都写同一个文件名，
                # 读起来就是「这个任务在另一份（同名的）题集里又出现了一次」，
                # 也正是「你把同一个路径写了两次」这个操作错误的线索。
                if source.name not in first.duplicate_in:
                    first.duplicate_in.append(source.name)
                    divergence = _duplicate_divergence(first, question)
                    if divergence:
                        first.duplicate_divergence.append(f"{source.name}：{divergence}")
                continue
            question.source_testset = source.name
            seen[question.task_id] = question
            merged.append(question)
    return renumber(merged)


def dedup_summary(questions: Iterable[Question]) -> list[dict[str, Any]]:
    """合并去重留下的痕迹：一题一行，含「采用了哪一份」与「还在哪几份里出现过」。

    合并题集时去重是必要的（``task_id`` 是主键），但"少了几道题"必须能查——这张
    表就是那笔账，报告第 8 页照它落盘。``与采用版本的差异`` 那一栏回答的是另一个
    问题：留下的这份与被丢下的那几份**内容是否一样**（只比题面、维度权重、必有
    数据工具——那三项决定同一道题怎么判）。一致时写「无」，不写空串。
    """
    rows: list[dict[str, Any]] = []
    for question in questions:
        if question.duplicate_in:
            rows.append({
                "任务ID": question.task_id,
                "采用来源": question.source_testset,
                "重复出现在": "、".join(question.duplicate_in),
                "与采用版本的差异": "；".join(question.duplicate_divergence)
                                    or "无（题面、维度权重、必有数据工具一致）",
            })
    return rows


def select_sample(questions: list[Question], per_round: int) -> list[Question]:
    """``--sample``：取**前** ``per_round`` 题（0 = 全量），取完重排题号。

    Smoke12 是单批次而不是三轮，所以抽样就是一个前缀。名字保留是因为命令行参数叫
    ``--sample``；随机抽样另见 :func:`select_random`。
    """
    if per_round <= 0:
        return renumber(questions)
    return renumber(questions[:per_round])


def draw_positions(total: int, count: int, seed: int | None = None) -> list[int]:
    """``--sample-random`` 的抽签：从 ``total`` 里随机取 ``count`` 个**原始位置**（升序）。

    单独成一个函数，是为了让「这次到底抽了哪几题」可核对。``renumber`` 会把抽中的
    题重排成 1..N，只看重排后的题号**永远像"又跑了前几题"**——实测 20261106 的两批
    同 seed，抽中的原始题号分别是 1/11 与 1/2/11，而控制台两次都打印
    「本批题号 [1, 2]」「[1, 2, 3]」，看的人只能怀疑抽样根本没随机。
    :func:`select_random` 与本函数共用同一次抽签，两处不会漂。
    """
    if count <= 0 or count >= total:
        return list(range(total))
    return sorted(random.Random(seed).sample(range(total), count))


def select_random(
    questions: list[Question], count: int, seed: int | None = None
) -> list[Question]:
    """``--sample-random``：随机抽 ``count`` 题，抽完重排题号。

    抽中的题按它们在原题序里的先后排（而不是抽签顺序）：trace 表与报告读起来仍是
    书的顺序，而「抽哪几题」仍然是随机的（抽签本身见 :func:`draw_positions`）。
    ``seed`` 给了就是可复现的一批——同 seed 同题集抽出同一组题，便于「昨天那几题
    再跑一遍」；**不给 seed 每次换一组**，这正是 ``--sample-random`` 的用处。

    重排放进函数里而不是交给调用方，是因为这件事忘一次就是**静默错位**（见
    :func:`renumber`），而不是报错。
    """
    if count <= 0 or count >= len(questions):
        return renumber(list(questions))
    return renumber([questions[position]
                     for position in draw_positions(len(questions), count, seed)])


def write_query_workbook(questions: Iterable[Question], path: Path) -> Path:
    """Emit the single-column ``query`` workbook the batch runners accept.

    All three runners read ``wb.sheetnames[0]`` with a fixed header row and
    recognise only a literal ``query`` column, so the Smoke12 workbook cannot
    be handed to them directly.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "query"
    sheet.append(["query"])
    for question in questions:
        sheet.append([question.query])
    workbook.save(path)
    return path


def write_questions_json(questions: Iterable[Question], path: Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = [q.to_json() for q in questions]
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def selftest() -> list[str]:
    """多份题集合并的口径自检：不联网、不读真实题集。

    盯三件**不会抛异常、却会让报告静默错位**的事：路径写法没归一（``a.xlsx,b.xlsx``
    被当成一个不存在的文件名）、题号没重排（第二卷的题还带着它自己的 ``1..N``）、
    来源没打标（合并之后分不出这一行出自哪一卷）。**去重**是刻意做成"静默会出事"
    的：同一道题在两份题集里出现时，若两份都留下来，报告行、过程合同与动态 Gold
    会互相顶掉而排名照样算得出来，所以这里正面验「只跑一遍 + 留下痕迹」。
    """
    import shutil
    import tempfile

    problems: list[str] = []

    def expect(condition: bool, message: str) -> None:
        if not condition:
            problems.append(message)

    # 1) 一份 / 多份的各种写法都要归一成路径列表。
    expect([p.name for p in _normalise_paths("a.xlsx")] == ["a.xlsx"],
           "单份路径被归一成了别的东西")
    expect([p.name for p in _normalise_paths("a.xlsx,b.xlsx")] == ["a.xlsx", "b.xlsx"],
           "逗号分隔的多份题集没被拆开——会被当成一个不存在的文件名")
    expect([p.name for p in _normalise_paths(" a.xlsx ; b.xlsx ")] == ["a.xlsx", "b.xlsx"],
           "分号/空格写法的多份题集没被拆干净")
    expect(len(_normalise_paths([Path("a.xlsx"), Path("b.xlsx")])) == 2,
           "列表写法的多份题集没被认出来")
    expect(len(_normalise_paths(None)) >= 1, "没传路径时没有回退到配置里的题集")
    expect(len(_normalise_paths("")) >= 1, "传了空串时没有回退到配置里的题集")

    # 2) 合并语义：题号重排 + 来源打标 + 查重。
    folder = Path(tempfile.mkdtemp(prefix="testset_selftest_"))
    first, second = folder / "甲卷.xlsx", folder / "乙卷.xlsx"
    for path in (first, second):
        path.write_bytes(b"placeholder")

    saved_reader = read_questions

    def fake_reader(path: Any) -> list[Question]:
        stem = Path(path).stem
        return [
            Question(task_id=f"{stem}-Q{i}", round_index=1, round_sheet="卡片",
                     seq_in_round=i, query="占位题面")
            for i in (1, 2)
        ]

    try:
        # ``load_questions`` 走的是**模块全局**的 ``read_questions``，所以这里必须
        # 改全局而不是局部名字，否则替换不会生效（自检就会假装通过）。
        globals()["read_questions"] = fake_reader

        merged = load_questions([str(first), str(second)])
        expect([q.task_id for q in merged] == ["甲卷-Q1", "甲卷-Q2", "乙卷-Q1", "乙卷-Q2"],
               f"合并顺序不对：{[q.task_id for q in merged]}")
        expect([q.seq_in_round for q in merged] == [1, 2, 3, 4],
               "合并后题号没有重排成一条连续序列——下游按题号派发会撞车")
        expect([q.source_testset for q in merged]
               == ["甲卷.xlsx", "甲卷.xlsx", "乙卷.xlsx", "乙卷.xlsx"],
               "来源题集没有逐条打标——合并之后分不出这一行出自哪一卷")

        # 同一份传两次：只跑一遍，且要说得出"多出来的那一次是哪本"。
        twice = load_questions([str(first), str(first)])
        expect(len(twice) == 2,
               f"同一份题集传两次应当只跑 2 题，实得 {len(twice)} 题")
        expect([q.duplicate_in for q in twice] == [["甲卷.xlsx"], ["甲卷.xlsx"]],
               "同一份题集传两次时没有记下重复来源")

        # 跨题集同一任务ID：先出现的那份为准，后一份只记痕。
        globals()["read_questions"] = lambda path: [
            Question(task_id="LEG-001", round_index=1, round_sheet="卡片",
                     seq_in_round=1, query="占位题面")
        ]
        shared = load_questions([str(first), str(second)])
        expect(len(shared) == 1 and shared[0].source_testset == "甲卷.xlsx",
               "跨题集重复的任务ID没有按「先出现的为准」去重")
        expect(shared[0].duplicate_in == ["乙卷.xlsx"],
               "跨题集重复的任务ID没有记下重复来源")
        expect(len(dedup_summary(shared)) == 1,
               "去重痕迹没有进 dedup_summary，报告第 8 页会查不到")
        expect(shared[0].seq_in_round == 1, "去重后题号没有重排")

        # 内容不一致：同一任务ID 在另一份里题面/权重/工具不同。这条痕比「重复」更
        # 重要——「先出现为准」会让人以为两份一样，而 P 的分母取决于书单顺序。
        globals()["read_questions"] = lambda path: [
            Question(task_id="LEG-001", round_index=1, round_sheet="卡片",
                     seq_in_round=1, query="甲卷题面", reference_tools="FinQuery",
                     card_dimensions={"correctness": {"weight": 40}})
        ] if Path(path) == Path(first) else [
            Question(task_id="LEG-001", round_index=1, round_sheet="卡片",
                     seq_in_round=1, query="乙卷题面",
                     reference_tools="AnnouncementData",
                     card_dimensions={"correctness": {"weight": 20}})
        ]
        diverged = load_questions([str(first), str(second)])
        note = diverged[0].duplicate_divergence
        expect(bool(note) and "题面" in note[0],
               f"同一任务ID 在两份里内容不同，没记下差异：{note}")
        row = dedup_summary(diverged)[0]
        expect("题面" in str(row.get("与采用版本的差异", "")),
               "dedup_summary 没把内容差异带出去，报告第 8 页只会写「重复」")
        expect("必" not in str(row.get("与采用版本的差异", ""))
               or "必有数据工具" in str(row.get("与采用版本的差异", "")),
               "dedup_summary 的差异栏写法与 _duplicate_divergence 不一致")

        # 3) 随机抽题（``--sample-random``）：抽完必须重排题号，且同 seed 可复现。
        # 重排这件事忘一次就是静默错位——轨迹按位置打序号，题号不跟着走，
        # 报告会把这一题的答案算到另一题头上，而全程不抛异常。
        globals()["read_questions"] = lambda path: [
            Question(task_id=f"{Path(path).stem}-Q{i}", round_index=1,
                     round_sheet="卡片", seq_in_round=i, query=f"占位题面 {i}")
            for i in range(1, 6)
        ]
        pool = load_questions([str(first)])
        expect([q.seq_in_round for q in pool] == [1, 2, 3, 4, 5],
               f"5 题题池的题号不是 1..5：{[q.seq_in_round for q in pool]}")
        pool_ids = [q.task_id for q in pool]

        fixed = select_random(pool, 3, 20261026)
        picked_ids = [q.task_id for q in fixed]
        expect(len(picked_ids) == 3, f"随机抽题没抽够：{picked_ids}")
        expect(len(set(picked_ids)) == 3, f"随机抽题抽到了重复的题：{picked_ids}")
        expect(set(picked_ids) <= set(pool_ids), f"抽到了题池以外的题：{picked_ids}")
        expect([q.seq_in_round for q in fixed] == [1, 2, 3],
               f"随机抽题后题号没重排成 1..3：{[q.seq_in_round for q in fixed]}"
               "（轨迹会挂到别的题上）")
        expect(picked_ids == [tid for tid in pool_ids if tid in set(picked_ids)],
               f"抽中的题没按原题序排好：{picked_ids}")
        expect([q.task_id for q in select_random(pool, 3, 20261026)] == picked_ids,
               "同一个 seed 抽出了不同的题——这条命令不可复现")
        # 抽中的**原始题号**要能报出来：renumber 之后一律是 1..N，只印重排后的
        # 题号，看的人只会以为抽样从来没随机过。
        drawn = draw_positions(5, 3, 20261026)
        expect(drawn == sorted(drawn) and len(set(drawn)) == 3
               and all(0 <= p < 5 for p in drawn),
               f"抽签位置不是升序且不重复的合法下标：{drawn}")
        expect([pool[p].task_id for p in drawn] == picked_ids,
               "draw_positions 与 select_random 抽的不是同一组题")
        expect(draw_positions(5, 0, 1) == [0, 1, 2, 3, 4],
               "count=0 时抽签应当返回全量位置")
        expect(len({tuple(draw_positions(12, 3, s)) for s in range(8)}) > 1,
               "换 seed 抽出来的是同一组题——随机抽样退化成前缀抽样了")
        expect(len(select_random(pool, 0, 1)) == 5, "count=0 应当是全量（不抽）")
        expect(len(select_random(pool, 99, 1)) == 5, "count 超过题数时应当是全量")
    finally:
        globals()["read_questions"] = saved_reader
        shutil.rmtree(folder, ignore_errors=True)

    return problems
