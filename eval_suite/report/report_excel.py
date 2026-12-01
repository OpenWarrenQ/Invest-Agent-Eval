"""Excel report writer, aligned to the frozen RETRO36 result workbooks.

Each perspective produces its own workbook with the same eight sheets and the
same column names as ``RETRO36-视角{一,二}...xlsx``, so this round's output can
be diffed against the previous one sheet by sheet.  Sheet and column names are
therefore *not* free to be renamed.

The two perspectives share every underlying number; they differ only in how the
dimension weights are normalized (P1 conditions on available weight, P2 excludes
efficiency and renormalizes over 95% coverage), so the writer is parameterised
by perspective rather than duplicated.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re
from typing import Any, Iterable, Mapping, Sequence

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from eval_suite.core import config
from eval_suite.report import naming as NAMING
from eval_suite.report.task_seq import seq_index
from eval_suite.core import deliverables as DELIV
from eval_suite.core import usage_cost as UC
from eval_suite.layer2 import layer2_report as L2R
from eval_suite.core.scoring_inputs import SCORING_INPUTS
from eval_suite.scoring.results import (
    EvalResults,
    PERSPECTIVE_TITLE,
    PERSPECTIVES,
    RunRecord,
    build_evidence,
    gold_scope_note,
    weight_range,
)
from eval_suite.scoring.scoring import DimensionScore, HardGateFinding, RunScore

# --------------------------------------------------------------------------
# Column definitions (frozen -- do not rename)
# --------------------------------------------------------------------------

COLS_SUMMARY = ["项目", "值"]

COLS_RANKING = [
    "平台", "正式平均分", "排名", "P0次数", "P1运行数",
    "Direct平均分", "Dynamic平均分", "可评分覆盖",
    # 「汇总分母」与被剔除的运行数必须跟着均值一起出现：均值只有在知道自己
    # 对哪些题算过之后才可解释（2026-10-25 口径：跑满次数仍答不出来的题，
    # P1 级要从该平台的汇总里剔除）。
    "汇总分母", "剔除运行数", "剔除题",
    "主要优势", "主要风险",
]

COLS_PER_QUESTION = [
    "运行ID", "任务ID", "任务名称", "平台", "Direct/Dynamic", "题型",
    "原始维度加权分", "过程扣分", "扣分原因", "HardGate状态", "HardGate封顶后得分", "人工调整",
    "正式最终分", "主要扣分原因", "证据完整度状态", "采集卡相对路径",
    "正式结果状态", "可评分权重", "归一化规则", "评分视角ID", "评分政策ID",
]

COLS_DIMENSION = [
    "测评批次", "评分视角ID", "运行ID", "任务ID", "平台", "Direct/Dynamic",
    "题型", "评分维度", "维度是否适用", "维度权重", "评分状态", "维度所有权",
    "排除原因", "Primary Judger ID", "Primary维度分", "Primary正式打分理由",
    "Primary证据ID", "Primary证据置信度", "Primary证据缺口",
    "Secondary Judger ID", "Secondary维度分", "Secondary正式打分理由",
    "Secondary证据ID", "Secondary证据置信度", "Secondary证据缺口",
    "双方分差", "是否构成重大分歧", "共识结果", "是否进入人工复核", "人工调整",
    "最终维度分", "最终分数来源", "最终采用理由", "最终证据ID",
    "对应HardGate裁决ID", "原始记录定位", "采集卡相对路径", "评分政策ID",
    "Validator分数", "Validator封顶值", "Validator理由", "Validator证据ID",
    "人工裁决ID", "人工裁决证据ID", "最终状态", "源文件", "源工作表", "源记录ID",
]

COLS_EVIDENCE = [
    "证据ID", "运行ID", "任务ID", "平台", "对应维度", "亦用于维度", "证据类型",
    "证据来源文件", "来源工作表", "源记录定位", "文件名及相对路径", "关键证据摘录",
    "支持或反驳", "数据时点", "是否完成后置核验", "核验结果", "证据可信状态",
    "缺口或限制", "被引用次数",
]

COLS_DISPUTE = [
    "裁决ID", "运行ID", "任务ID", "平台", "评分维度",
    # 分数**单独成列**（用户第 4 项）。原先分数是拼在「…理由摘要」单元格开头
    # 的（``f"{score}: {reason}"``），人阅时要在一坨文字里找数字。现在拆成
    # 分数列 + 理由列，理由不再被 500 字上限连累。
    "Primary维度分", "Primary理由摘要",
    "Secondary维度分", "Secondary理由摘要",
    "分歧类型", "分歧幅度", "是否超限（分差≥2）", "分数填充说明",
    "关联证据ID", "人工裁决结果", "是否调整维度分", "调整前分数", "调整后分数",
    "最终采用理由", "审核状态", "审核日期", "规则版本",
    "人工决定", "确认级别", "处理效果", "审核人", "审核备注",
]

COLS_HARDGATE = [
    "HardGate裁决ID", "运行ID", "任务ID", "平台", "候选等级", "触发规则", "提出方",
    "Primary判断", "Primary理由", "Secondary判断", "Secondary理由", "关联证据ID",
    "人工最终裁决", "封顶前得分", "封顶后得分", "正式裁决理由", "裁决状态",
    "人工决定", "确认级别", "处理效果", "审核人", "审核备注",
]

#: 人工审核下拉枚举。字段值先落在「人工决定」列，后续由审核人改选；
#: 这里只约束可选值，不替审核人做判断。
HUMAN_DECISIONS = (
    "待审核", "驳回候选项", "确认P1", "确认P0", "证据不足待补",
)

COLS_AUDIT = ["项目", "值"]

#: 过程轨迹明细。思考全文/计划项/审批各占一行——与跑批脚本的
#: ``思考与计划`` 工作表同构，只是并到了评测结果里，便于和分数对照着看。
COLS_PROCESS = [
    "运行ID", "任务ID", "平台", "类型", "序", "步骤", "内容", "状态", "采集卡相对路径",
]

#: 子 Agent 明细。每个子会话一行——与跑批脚本的 ``子Agent明细`` 工作表同构，
#: 并到评测结果里便于和效率分对照。没有子 Agent 的题不占行（那张表是空的）。
COLS_SUBAGENT = [
    "运行ID", "任务ID", "平台", "子Agent序号", "子AgentID", "标签", "状态",
    "耗时(秒)", "输入Token", "输出Token", "缓存Token(读)", "总Token",
    "可计费Token", "工具调用数", "工具名", "Skill",
    # 子 Agent 的用量并为父题贡献了多少——效率口径是父+子合计，这一列说明
    # 「合计里有多少是子 Agent 花的」。
    "占本题可计费Token比", "采集卡相对路径",
    # 子 Agent 的思考链路（2026-10-12 加）。见「题面」列同理：审计要求任何模型
    # 输出都能看到，子会话的思考不能只在子 Agent 明细里给个计数。
    "思考块数", "思考字符数", "思考轨迹",
]

#: 子 Agent 的**逐次**工具调用：一次调用一行，粒度与主 Agent 的工具调用一致。
#: ``子Agent明细`` 只到「每个子会话一行 + 调用了几次」，这张表回答「那几次分别
#: 调了什么、参数是什么、返回了什么、有没有失败」——排查并行架构时缺了它就只能
#: 看到总量。父会话没有对应的表，因为父会话的逐次调用已经在跑批 trace 里。
COLS_SUBAGENT_TOOL = [
    "运行ID", "任务ID", "平台", "子AgentID", "子Agent标签", "子Agent序号", "调用序",
    "工具名", "工具入参", "工具返回", "错误", "状态",
    "采集卡相对路径",
]

#: 逐次调用的结果计数。对应回收卡第十节「运行指标」与第八节「错误/重试」，
#: 那些字段在人工填卡时全靠肉眼数——这里直接给出。
#: 父会话与子 Agent 各一组，口径完全相同（``metrics._outcome_counts``），
#: 所以「子 Agent 是不是比父 Agent  more 撞墙」这类问题可以横着比。
COLS_OUTCOMES = [
    "运行ID", "任务ID", "平台", "层级",
    "工具调用次数", "成功次数", "失败次数", "空结果次数", "同参重调次数",
    "成功率", "重试次数(澄清轮次)", "总耗时秒", "可计费Token",
    # 0 和「没采到」必须能分开：没有这张表时子 Agent 计数全为 0，看着像
    # 「一次都没失败」，其实是没数据。
    "子Agent明细是否采集", "采集卡相对路径",
]

#: Excel hard-caps a cell at 32767 characters; leave room for the truncation note.
_PROCESS_CELL_LIMIT = 32000

#: Layer 1B 相对比较（方案 §10）：一行一个比较组，即"三个 Agent 一次对比"的逐题结论。
#: 这些是**关系**不是分数，所以没有分数字段，也没有权重——名次在这里不折算成分。
COLS_LISTWISE = [
    "任务ID", "相对结论", "最优平台", "未决关系数", "达标平台", "未达标平台",
    "未决平台", "被阻断候选", "一致性", "候选集合版本",
]

#: 平台级计数。与 HTML 报告的「平台级计数 / 两两胜负矩阵」同源，共用
#: ``results.listwise`` 这一份视图，避免两处各算一遍。
COLS_LISTWISE_BOARD = [
    "平台", "名次", "同题最优次数", "两两胜-负", "达标/未达标/未决",
    "被阻断", "参与组数", "与其他平台胜场",
]

#: Layer 1C「相对比较与绝对评分一致性复核」人审入口（方案 §11，用户第 6 项）。
#: 一行一个（比较组 × 维度）的复核结论。这不是自动改分的表：最后四列**留空给人工填写**
#: （结论 / 修订理由 / 受影响范围 / 局部重算记录），系统只负责把"哪里可能对不上"摆出来。
#: 审核人不必自己去排名里找问题，也不必把相对结论与绝对分机械对照。
COLS_CONSISTENCY_REVIEW = [
    "题目", "维度", "维度中文", "相对比较组", "相对比较一致性", "相对结论",
    "异常类型", "触发依据", "严重程度", "建议处理动作",
    "绝对维度分（各平台）", "采用来源", "Validator 约束", "判分理由", "证据引用",
    "人工结论（待填）", "修订理由（待填）", "受影响范围（待填）", "局部重算记录（待填）",
]

#: 指向具体问题的异常算"需处理"，其余（低区分度 / 不可核验）算"观察"。
_REVIEW_ACTIONABLE = {"order_reversed", "score_spread", "fact_conflict", "scale_drift"}

#: 成本总账（用户第 4/7 项）：把「这一批评测到底花了多少钱、这个数是怎么算出来的」
#: 摆成一张能逐行核对的表。**与 HTML 的「成本总账」页同源**（``usage_cost``），
#: 两个产物用同一份账，读者拿 Excel 和网页对不上时才有东西可比。
#:
#: 一行一个「可计费对象」：跑批平台拆成父会话与子 Agent 两行、评委一行、动态 Gold
#: 一行，再跟上各段合计。列里除了量与本行金额，还带三个**留痕**字段——单价依据、
#: 记录成本、差异：金额是按哪条价目算的、另一个函数独立算出来是多少、两者差多少。
COLS_COST = [
    "口径", "对象", "模型", "单价依据", "运行/调用数",
    # 「原生」三列 = 采集卡上逐格抄下来的数；「计费」三列 = 按计费口径拆出来的数。
    # 两套都摆出来是因为它们**不总相等**：有的平台输入含缓存（要减掉），有的
    # 平台输入不含缓存（原样作 fresh）。只给一套的话，拿 Excel 对采集卡的人会看到
    # 同一个输入的 Token 两个数，然后合理怀疑谁算错了。
    "原生输入Token", "原生缓存读Token", "原生输出Token", "原生总Token", "原生子AgentToken",
    "计费Fresh输入", "计费缓存命中", "计费输出", "计费可计费Token",
    "输入费", "缓存费", "输出费", "成本", "币种",
    "记录成本", "差异", "说明",
]

#: 单价表：本批**实际生效**的每一档单价，连口径一起落盘。改价之后回头核对金额时，
#: 不用去翻三个月前的配置文件——这张表就是当时那一版。
COLS_PRICE = [
    "口径", "模型/键", "输入", "缓存命中", "输出", "币种", "说明",
]

_CONSISTENCY_OUTCOME_CN = {
    "reasonable": "合理（不改分）",
    "review_required": "需人工复核",
    "correction_proposed": "建议修订绝对分",
    "not_verifiable": "不可核验",
}

#: §12.1 过程合同：一行一个**仍缺的**合同项，缺几道题直接给数。合同项本身没有
#: 分值，所以这张表也没有分数字段——它回答的是「T/P/V/R 为什么不出分」。
COLS_CONTRACT = [
    "合同项", "中文名", "仍缺题数", "合同题数", "§12.1 要求", "需补采集字段", "说明",
]

#: Trace 采集覆盖（Layer 2 方案第五节 / 第七节第 2 步）：一行一个应采集字段。
#: 「缺它挡住」是采集事实与维度的对应关系，不是执行结论。
COLS_FIELD_AUDIT = [
    "采集字段", "优先级", "覆盖率", "采到条数", "总条数", "缺它挡住", "用途",
]

#: Layer 2 过程质量（方案 §12）：一行一个 run×顶层维度分。UNKNOWN/HOLD 一律留白，
#: 不折 0（§12.6）；Planning 作为条件诊断单独成行（§12.5）。
#: Layer 2 过程质量（方案 §12）。最后四列是**与正式分的对账**：
#: 同一个 ``metric_id`` 在 04 表（Layer 1A，进正式分）和本表（Layer 2 过程引擎）
#: 各有一套结论，输入不同、口径也不同。不并排放，读者只会看到"17 表这里空着、
#: 04 表那里有分"，然后合理怀疑数据丢了——实测就是这么被问上来的。
COLS_LAYER2 = [
    "运行ID", "任务ID", "平台", "维度", "维度中文", "状态",
    # 三条来源分并排：Judge（两条）、过程公式分、合成后的最终分。少了任何一条，
    # 读者都得回到 04 表去猜"这个 3.5 是怎么来的"。
    "Judge共识(0-5)", "J1分(0-5)", "J2分(0-5)",
    "过程分(0-5)", "过程分覆盖率", "过程公式与代入",
    "最终分(0-5)", "最终分(0-100)", "加权贡献(百分制)", "合成公式",
    "总评分(0-100)", "总评状态", "总评分说明",
    "权重(正式分)", "最终分来源", "定分依据", "是否计入正式分",
    "过程合同就绪", "跨平台可比", "子项", "子项状态", "子项分", "说明",
]

#: Layer 3A 评分前准入（方案 §8）：一行一条准入门检查记录。``检查状态`` 是检查器
#: 自己的结论（PASS/FAIL/UNKNOWN/N/A），**不是**平台得分（§16 两种状态性质不同）。
COLS_LAYER3A = [
    "检查ID", "准入门", "规则名", "运行ID", "任务ID", "检查状态", "原因码",
    "就绪动作", "受影响维度", "观测值", "修复动作", "证据引用",
]

#: Layer 3A 逐维证据就绪矩阵（方案 §8.3／§17「运行×维度证据就绪矩阵」）。
COLS_LAYER3A_MATRIX = ["运行ID", "任务ID", "平台", "维度", "维度中文", "就绪状态"]

#: Layer 3B 检查族（方案 §14.1 的八类检查）：一族一行。
COLS_LAYER3B_FAMILY = [
    "检查族", "族名", "族状态", "关键族", "受影响维度", "分数动作", "失败影响", "说明",
]

#: Layer 3B 逐项检查（方案 §14.1）：一行一项，VALID/HOLD/INVALID 原样保留。
COLS_LAYER3B_CHECK = [
    "检查族", "检查ID", "状态", "观测", "说明", "受影响维度", "分数动作", "修复动作",
]

#: Layer 3 总体与发布门禁（方案 §14.3／§16）：一行一项，含未满足的发布条件。
COLS_LAYER3_RELEASE = ["层级", "项目", "值"]

#: 方案 §17 产出文件索引：文档名 -> 本批次真实路径。它是"交付物齐不齐"的
#: 唯一自检入口，取代过去靠人记 `layer3a_report.json` 对应哪个 §17 名称。
COLS_DELIVERABLE = ["§17 文件", "实际产物", "用途", "必需性", "状态"]

#: 首次失败与重试明细（用户第 3 项）。**视角无关**：失败序列与从哪个视角看无关，
#: 所以两份工作簿都带；只在其中一份放，读者会以为另一个视角没记录失败。
COLS_FAILURE = [
    "运行ID", "任务ID", "平台", "Direct/Dynamic", "执行状态", "Trace可见性",
    "工具调用总数", "失败调用数", "子Agent失败调用数",
    "是否首次失败", "首次失败·第几次调用", "首次失败·工具", "首次失败·状态", "首次失败·错误",
    "恢复尝试次数", "是否恢复", "未恢复工具",
    "过程扣分", "扣分说明", "明细", "采集卡相对路径", "评分视角ID",
    # 补跑四列（2026-10-20）：与「工具调用内的瞬时故障重试」是两件事，所以单独成列。
    # 「补跑次数 0」与「补跑后可用 否」同时出现，说的才是「补过但没救回来」。
    "补跑次数", "补跑原因", "补跑后可用", "补跑额外耗时(秒)",
    # 执行链四列（2026-10-26）：这一格跑了几次、每次为什么结束、最终采用哪一次。
    # 与上面「补跑四列」不是同一件事：补跑列说的是"这一格被重发过吗"，
    # 执行链说的是"链上有哪几次执行、采用了哪一次、附件是哪一轮的"。
    "执行链·执行次数", "执行链·最终采用", "执行链·采用依据", "执行链·中断分类",
    "执行链·附件清单",
]


def _clip(text: Any) -> str:
    value = "" if text is None else str(text)
    if len(value) <= _PROCESS_CELL_LIMIT:
        return value
    return value[:_PROCESS_CELL_LIMIT] + "\n…[已截断]"

#: How many rows to keep in the ranking sheet before it becomes unreadable.
_MAX_RANKING_ROWS = 50

_HEADER_FILL = PatternFill("solid", fgColor="1F3864")
_HEADER_FONT = Font(color="FFFFFF", bold=True, size=10)
_WRAP = Alignment(wrap_text=True, vertical="top")


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def _fmt(value: Any) -> Any:
    """Excel-safe cell value."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, float):
        return round(value, 4)
    if isinstance(value, (list, tuple, set)):
        return "、".join(str(v) for v in value)
    if isinstance(value, dict):
        return "; ".join(f"{k}={v}" for k, v in value.items())
    return value


def _with_query(
    columns: Sequence[str],
    rows: Sequence[dict[str, Any]],
    queries: dict[str, str],
    *,
    clip: int = 120,
) -> tuple[list[str], list[dict[str, Any]]]:
    """给缺题面的表插一列「题面」，紧跟「任务ID」。

    用户第 4 项：报告要么是人阅版，光有 ``LEG-017`` 读者不知道这题问的是什么。
    只认 ``任务ID`` 的表都补一列，这样任何一张 sheet 都能自解释。

    插入位置固定在「任务ID」右侧——**不是追加到末尾**，否则宽表横向滚动时
    题面和题号离得太远，等于没加。没有「任务ID」列的表原样返回。
    """
    if "任务ID" not in columns or "题面" in columns:
        return list(columns), list(rows)
    at = list(columns).index("任务ID") + 1
    new_columns = list(columns)
    new_columns.insert(at, "题面")
    new_rows: list[dict[str, Any]] = []
    for row in rows:
        text = queries.get(str(row.get("任务ID") or ""), "")
        if len(text) > clip:
            text = text[:clip] + "…"
        item = dict(row)
        item["题面"] = text
        new_rows.append(item)
    return new_columns, new_rows


def _with_seq(
    columns: Sequence[str],
    rows: Sequence[dict[str, Any]],
    seqs: dict[str, str],
) -> tuple[list[str], list[dict[str, Any]]]:
    """给带「任务ID」的表插一列「题号」（``qNN``），紧跟「任务ID」。

    用户第 1 项：报告里只有 ``PRE-001``，而跑批 trace 是按**序号**排的
    （``01_traces`` 的「序号」列、``run_id`` 尾段）。拿到一个可疑的格子
    （这一格分低、那条轨迹像是串了题），得靠题面在 trace 里翻行才能定位；
    ``qNN`` 摆出来之后按序号直接回查。位置固定在「任务ID」右侧——**不是追加到
    末尾**，否则宽表横向滚动时题号与题目离得太远，等于没加。
    没有「任务ID」列的表原样返回，不是每张表都按题平铺。
    """
    if "任务ID" not in columns or "题号" in columns:
        return list(columns), list(rows)
    at = list(columns).index("任务ID") + 1
    new_columns = list(columns)
    new_columns.insert(at, "题号")
    new_rows: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["题号"] = seqs.get(str(row.get("任务ID") or ""), "—")
        new_rows.append(item)
    return new_columns, new_rows

def _with_source_testset(
    columns: Sequence[str],
    rows: Sequence[dict[str, Any]],
    sources: dict[str, str],
    *,
    enabled: bool,
) -> tuple[list[str], list[dict[str, Any]]]:
    """多份题集合并评测时，给每张表插一列「来源题集」，紧跟「任务ID」。

    合并之后题号是从 1 开始的一条连续序列，光看 ``LEG-017`` 分不出它出自甲卷还是
    乙卷；这一列就是回答那个问题的。**只有一份题集时不插**——否则单题集的报告会
    凭空多出一列恒定的文件名，既有版式和历史产物就对不上了。
    """
    if not enabled or "任务ID" not in columns or "来源题集" in columns:
        return list(columns), list(rows)
    at = list(columns).index("任务ID") + 1
    new_columns = list(columns)
    new_columns.insert(at, "来源题集")
    new_rows: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["来源题集"] = sources.get(str(row.get("任务ID") or ""), "")
        new_rows.append(item)
    return new_columns, new_rows


def _sheet(workbook: Workbook, title: str, columns: Sequence[str],
           rows: Iterable[dict[str, Any]], *, widths: dict[str, int] | None = None):
    worksheet = workbook.create_sheet(title)
    worksheet.append(list(columns))
    for cell in worksheet[1]:
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(vertical="center")
    for row in rows:
        worksheet.append([_fmt(row.get(column)) for column in columns])
    worksheet.freeze_panes = "A2"
    if worksheet.max_row > 1:
        worksheet.auto_filter.ref = worksheet.dimensions

    for index, column in enumerate(columns, start=1):
        letter = get_column_letter(index)
        width = (widths or {}).get(column)
        if width is None:
            width = 12
            if any(token in column for token in ("理由", "摘录", "证据", "原因", "说明", "限制")):
                width = 46
            elif column in {"运行ID", "任务ID", "任务名称", "平台"}:
                width = 18
        worksheet.column_dimensions[letter].width = width
        if any(token in column for token in ("理由", "摘录", "证据", "原因", "限制", "优势", "风险")):
            for cell in worksheet[letter][1:]:
                cell.alignment = _WRAP

    # 「人工决定」是审核动作的唯一入口，必须是受控枚举；自由文本会让
    # 「确认P1」和「确认 P1」「P1确认」变成三个不同状态，后续统计无法对账。
    if "人工决定" in columns:
        column_index = list(columns).index("人工决定") + 1
        letter = get_column_letter(column_index)
        validation = DataValidation(
            type="list",
            formula1='"' + ",".join(HUMAN_DECISIONS) + '"',
            allow_blank=False,
        )
        validation.errorTitle = "人工决定取值不合法"
        validation.error = "请从下拉列表选择：" + " / ".join(HUMAN_DECISIONS)
        validation.promptTitle = "人工决定"
        validation.prompt = "请选择审核结论；未审核保持「待审核」。"
        validation.showErrorMessage = True
        validation.showInputMessage = True
        worksheet.add_data_validation(validation)
        last_row = max(worksheet.max_row, 2)
        validation.add(f"{letter}2:{letter}{last_row}")
    return worksheet


# --------------------------------------------------------------------------
# Row builders
# --------------------------------------------------------------------------

#: The frozen ``scoring-status-enums.json`` vocabulary.  The status slugs are
#: internal; every published sheet spells them the way the previous round did.
_STATUS_CN = {
    "scored": "已评分",
    "unscorable_missing_evidence": "不可评分—证据不足",
    "not_applicable": "不适用",
    "not_observed": "未观察到",
    "pending_adjudication": "待人工裁决",
    "excluded_by_policy": "政策排除",
}

#: 最终分来源。**一个维度只有一个最终分**，这一列说明它是怎么来的：
#: L2 三维是「Judge 共识 + 过程分」合成，其余维度按所有权取 Judge 或 Validator。
#: 保留英文 slug 在括号里，便于对着 JSON 产物复核。
_SOURCE_CN = {
    "judge_consensus": "双Judge共识（judge_consensus）",
    "judge_proxy": "Judge代理·过程未出分（judge_proxy）",
    "layer2_blend": "Judge+L2过程合成（layer2_blend）",
    "layer2_process": "L2过程分（layer2_process）",
    "validator": "Validator定分（validator）",
    "validator_cap": "Validator封顶（validator_cap）",
    "not_scored": "不可评分（not_scored）",
    "excluded_by_policy": "视角政策排除（excluded_by_policy）",
    # 确定性门禁（跑满次数仍无可用作答）把整条运行按 0 分计。slug 直接印在
    # 报告上会被读成"某个内部状态"，所以给一个能自解释的中文说法。
    "timeout_zero": "跑满次数归零（timeout_zero）",
}


def _source_cn(value: Any) -> str:
    if value is None or value == "":
        return ""
    return _SOURCE_CN.get(str(value), str(value))


#: Ownership as the frozen workbooks render it.  The pack itself only carries
#: the slugs, so the display names are a report-layer concern.
_OWNERSHIP_CN = {
    "validator_only": "Validator",
    "hybrid": "Hybrid",
    "judge_only": "Judge",
}


def _score_row(record: RunRecord, perspective: str, score: RunScore,
               results: EvalResults) -> dict[str, Any]:
    question = record.question
    weakest = sorted(
        (d for d in score.dimensions if d.final_score is not None),
        key=lambda d: (d.final_score or 0, -d.weight),
    )
    # The frozen workbook lists the weak dimensions as "覆盖度 2.0；证据 0.0" --
    # a pointer to which dimensions cost the run points, not an explanation.  The
    # explanation lives one sheet over, in 04_双Judger逐维度明细, which carries
    # both judges' rationale, the validator's evidence and the composition rule.
    # Inlining prose here made this sheet unreadable and broke the sheet-by-sheet
    # diff against the previous round.
    reasons = [f"{d.dimension_cn} {d.final_score:g}" for d in weakest[:3]]
    evidence_status = (
        "完整" if all(d.validator_status != "unknown" for d in score.dimensions)
        else "部分不可评分"
    )
    pending = score.result_status == "pending_adjudication" and score.hardgate_level != "无"
    unscorable = any(d.final_score is None for d in score.dimensions
                     if d.score_status not in {"not_applicable", "excluded_by_policy"})
    return {
        "运行ID": record.run_id,
        "任务ID": record.task_id,
        "任务名称": question.query[:60] if question else "",
        "平台": record.harness,
        "Direct/Dynamic": score.mode or (question.expected_mode if question else ""),
        "题型": question.task_type if question else "",
        "原始维度加权分": score.raw_score,
        # 过程扣分单独成列：正式最终分 = 原始加权分 − 过程扣分，把扣分藏在总分里
        # 会让"为什么这题比上一批低了 1.5 分"变成一件要翻别处才能回答的事。
        "过程扣分": score.process_penalty or "",
        "扣分原因": score.penalty_reason,
        # "P0（待裁决）" reads as a candidate; a bare "P0" reads as a decided
        # verdict, which is exactly the misreading this column invites. 确定性
        # 门禁是第三种情况（已生效），交给 helper 统一措辞。
        "HardGate状态": _hardgate_status_label(score),
        "HardGate封顶后得分": score.capped_score,
        "人工调整": "",
        "正式最终分": score.official_score,
        "主要扣分原因": "；".join(reasons),
        "证据完整度状态": evidence_status,
        "采集卡相对路径": str(record.runlog.get("environment", {}).get("source_trace") or ""),
        "正式结果状态": _result_status_cn(score, unscorable),
        "可评分权重": score.available_weight,
        "归一化规则": results.diagnostics.get("normalization", {}).get(perspective, ""),
        "评分视角ID": results.diagnostics.get("perspective_ids", {}).get(perspective, perspective),
        "评分政策ID": results.diagnostics.get("policy_ids", {}).get(perspective, ""),
    }


def _suite_name(results: EvalResults) -> str:
    """这套题集叫什么，取自题卡总览页标题（``Question.original_suite``）。

    取不到就写「本批」而不是猜一个名字：标签错的报告比标签含糊的报告更难发现。
    """
    for question in (results.questions or {}).values():
        if question.original_suite:
            return question.original_suite
    return "本批"


def _result_status_cn(score: RunScore, unscorable: bool) -> str:
    """The frozen 通过 / 需修订 / 待人工裁决 vocabulary.

    A run is 需修订 when a dimension could not be scored at all -- there is
    something for a reviewer to fix -- and 通过 only when every applicable
    dimension produced a number.
    """
    if score.result_status == "not_scorable":
        return "不可评—无实质答案"
    if score.result_status == "pending_adjudication":
        return "已生效·确定性门禁" if _auto_gate_only(score) else "待人工裁决"
    if score.result_status == "adjudicated":
        return "已裁决（受限）"
    return "需修订" if unscorable else "通过"


def _auto_gate_only(score: RunScore) -> bool:
    """这条运行的 HardGate 是不是**全部**由确定性规则自动判定的。

    只要还混着一条未裁决的 Judge 候选，就得按"待人工裁决"处理——那种情况下
    人工裁决仍然是下一步动作。两者在内部共用 ``pending_adjudication`` 这个状态串
    （见 ``scoring.apply_hardgate``），但在报告上一个是**待办**、一个是**结论**。
    """
    findings = list(score.hardgate or [])
    if not findings:
        return False
    return (all(f.deterministic for f in findings)
            and not any(f.human_decision == "pending" for f in findings))


def _hardgate_status_label(score: RunScore) -> str:
    """「HardGate状态」列。**不带括号的裸等级**会被读成已生效的判决，所以必须
    说清是"待裁决"还是"已按确定性规则生效"（2026-10-25 新增第二类）。"""
    if score.hardgate_level == "无":
        return "无"
    if _auto_gate_only(score):
        return f"{score.hardgate_level}（已生效·确定性规则）"
    if score.result_status == "pending_adjudication":
        return f"{score.hardgate_level}（待裁决）"
    return score.hardgate_level


def _adoption_note(dimension: DimensionScore) -> str:
    """The frozen ``最终采用理由``: which side's number was adopted, and why.

    The previous round wrote a short procedural sentence here ("采用双Judger共识
    结果。") and left the arithmetic to the neighbouring columns.  The composition
    note is appended only where it carries something those columns do not -- a
    ``MIN`` against a ceiling, or a ceiling that was absent -- so the cell never
    restates what ``Validator分数`` and ``Validator封顶值`` already show.
    """
    source = dimension.final_source
    if source == "validator":
        base = "采用 Validator 正式结果；依据见 Validator 字段与证据登记。"
    elif source == "validator_cap":
        base = "采用 Validator 上限封顶后的分数。"
    elif source == "judge_consensus":
        base = "采用双 Judger 共识结果。"
    elif source == "excluded_by_policy":
        base = "本视角政策排除该维度，不计入归一化。"
    elif source in {"layer2_blend", "layer2_process", "judge_proxy"}:
        # L2 三维：把"哪两个数、按什么权重、合成成几分"直接写进理由。
        # 只写"合成"两个字，人阅时还得回头去看 17 表和 JSON。
        return (dimension.note or "Layer 2 维度未产生分数").rstrip("。") + "。"
    elif source == "manual_adjudication":
        base = dimension.note or "采用人工裁决结果。"
    else:
        base = dimension.note or "该维度未产生分数。"
    if source == "judge_consensus" and dimension.validator_cap is None and dimension.note:
        return f"{base}{dimension.note}。"
    return base


#: ``_score_cell`` 在「这一维本期根本没产出分」时写的兜底文本。它取代的是**空白
#: 单元格**，不是 0——0 分是"答错了"，空白是"这里没有数"，而后者在「04_双Judger
#: 逐维度明细」上会让复核人分不清"漏填"和"没评"（2026-10-25 用户口径：这张表
#: 不许有空的分数格）。
_NO_SCORE = "未评分"


def _score_cell(value: Any, *, status: str, note: str = "",
                missing: str = _NO_SCORE) -> Any:
    """分数单元格**永不返回空**；写清楚为什么没有分。

    三种"没有分"要分开写，否则它们看起来是同一件事：

    * 本视角政策排除 / 测前 N/A：**这维度压根不该有分**，写"不产生分"；
    * 有 ``note``：按 ``note`` 说明（如"跑满 3 次仍无可用作答"、"Judge 未给出
      有效分"），这是复核人真正需要的线索；
    * 其余：``missing`` 兜底（调用方按维度所有权给出更准的说法，例如
      "该维度不由 Judge 计分"）。

    返回值可能是数字也可能是文本，两条下游都吃得住：Excel 直接写，
    ``manual_fixes._to_float`` 用正则取里头的数字、取不到就当"没有人工分"。
    """
    if value is not None:
        return value
    if status == "excluded_by_policy":
        return "本视角政策排除，不产生分"
    if status == "not_applicable":
        return "测前不适用，不产生分"
    text = str(note or "").strip()
    return f"{missing}——{text}" if text else f"{missing}——本维度本期无分数产出"


def _dimension_rows(record: RunRecord, perspective: str, score: RunScore,
                    results: EvalResults) -> list[dict[str, Any]]:
    question = record.question
    primary = record.judge_for("J1")
    secondary = record.judge_for("J2")
    evidence_index = {e.dimension: e.evidence_id for e in results.evidence
                      if e.run_id == record.run_id}
    # 「这一维为什么没有分」的说明，三列（主裁判/辅裁判/最终分）共用同一份：
    # 同一维上的空白是同一个原因，写成三份不同措辞只会让人以为有三种情况。
    # 所有权为 validator_only 的维度，Judge 本来就不该给分，那是一个**设计事实**，
    # 与"裁判没产出"不是一回事，所以走 ``missing`` 参数单独说明。
    rows: list[dict[str, Any]] = []
    for dimension in score.dimensions:
        dimension_note = str(dimension.note or "").strip()
        judge_missing = ("未评分（该维度按所有权不由 Judge 计分）"
                         if dimension.ownership == "validator_only" else _NO_SCORE)
        validator_missing = ("未评分（该维度不由 Validator 观测）"
                             if dimension.ownership == "judge_only" else _NO_SCORE)
        manual = dimension.manual_adjustment or {}
        adjustment = ""
        if manual:
            before = manual.get("before")
            before_text = (
                "本视角政策排除" if before is None and dimension.score_status == "excluded_by_policy"
                else ("" if before is None else _fmt(before))
            )
            adjustment = (
                f"{before_text} → {_fmt(manual.get('after'))}"
                f"（{manual.get('decision') or '人工裁决'}"
                + (f"；{manual.get('reviewer')}" if manual.get("reviewer") else "")
                + "）"
            )
        rows.append({
            "测评批次": results.batch_id,
            "评分视角ID": results.diagnostics.get("perspective_ids", {}).get(perspective, perspective),
            "运行ID": record.run_id,
            "任务ID": record.task_id,
            "平台": record.harness,
            "Direct/Dynamic": score.mode or (question.expected_mode if question else ""),
            "题型": question.task_type if question else "",
            "评分维度": dimension.dimension_cn,
            "维度是否适用": "否" if dimension.score_status in {"excluded_by_policy", "not_applicable"} else "是",
            "维度权重": dimension.weight,
            "评分状态": _STATUS_CN.get(dimension.score_status, dimension.score_status),
            "维度所有权": _OWNERSHIP_CN.get(dimension.ownership, dimension.ownership),
            "排除原因": dimension.note if dimension.score_status == "excluded_by_policy" else "",
            "Primary Judger ID": primary.model if primary else "",
            "Primary维度分": _score_cell(
                dimension.judge_primary, status=dimension.score_status,
                note=dimension_note, missing=judge_missing),
            "Primary正式打分理由": _judge_reason(primary, dimension.dimension),
            "Primary证据ID": evidence_index.get(dimension.dimension, ""),
            "Primary证据置信度": _judge_confidence(primary, dimension.dimension),
            "Primary证据缺口": "",
            "Secondary Judger ID": secondary.model if secondary else "",
            "Secondary维度分": _score_cell(
                dimension.judge_secondary, status=dimension.score_status,
                note=dimension_note, missing=judge_missing),
            "Secondary正式打分理由": _judge_reason(secondary, dimension.dimension),
            "Secondary证据ID": evidence_index.get(dimension.dimension, ""),
            "Secondary证据置信度": _judge_confidence(secondary, dimension.dimension),
            "Secondary证据缺口": "",
            "双方分差": _score_cell(
                dimension.judge_difference, status=dimension.score_status,
                note=dimension_note, missing="无法比较（不足两位裁判给出分数）"),
            "是否构成重大分歧": "是" if dimension.mandatory_review and dimension.judge_difference else "否",
            "共识结果": _score_cell(
                dimension.judge_consensus, status=dimension.score_status,
                note=dimension_note, missing=judge_missing),
            "是否进入人工复核": "是" if dimension.mandatory_review else "否",
            "人工调整": adjustment,
            "最终维度分": _score_cell(
                dimension.final_score, status=dimension.score_status,
                note=dimension_note, missing="未评分"),
            "最终分数来源": _source_cn(dimension.final_source),
            "最终采用理由": _adoption_note(dimension),
            "最终证据ID": evidence_index.get(dimension.dimension, ""),
            "对应HardGate裁决ID": _hardgate_ids(record, dimension.dimension, score),
            "原始记录定位": f"{record.run_id}:{dimension.dimension}",
            "采集卡相对路径": str(record.runlog.get("environment", {}).get("source_trace") or ""),
            "评分政策ID": results.diagnostics.get("policy_ids", {}).get(perspective, ""),
            "Validator分数": _score_cell(
                dimension.validator_score, status=dimension.score_status,
                note=dimension_note, missing=validator_missing),
            "Validator封顶值": _score_cell(
                dimension.validator_cap, status=dimension.score_status,
                note=dimension_note, missing=validator_missing),
            "Validator理由": dimension.validator_evidence,
            "Validator证据ID": evidence_index.get(dimension.dimension, ""),
            "人工裁决ID": manual.get("adjudication_id", ""),
            "人工裁决证据ID": "",
            "最终状态": (
                "人工修订" if manual and dimension.score_status != "excluded_by_policy"
                else _STATUS_CN.get(dimension.score_status, dimension.score_status)
            ),
            "源文件": str(record.runlog.get("environment", {}).get("source_trace") or ""),
            "源工作表": "",
            "源记录ID": record.run_id,
        })
    return rows


def _process_rows(results: EvalResults) -> list[dict[str, Any]]:
    """过程轨迹明细：思考全文 / 计划项 / 审批。

    计划只有摘要、没有明细行时（工作簿里没写 ``思考与计划`` 表），补一行摘要，
    免得「有计划但看不见计划内容」。
    """
    rows: list[dict[str, Any]] = []
    for record in results.records:
        runlog = record.runlog or {}
        source = str((runlog.get("environment") or {}).get("source_trace") or "")
        base = {
            "运行ID": record.run_id,
            "任务ID": record.task_id,
            "平台": record.harness,
            "采集卡相对路径": source,
        }
        plan = runlog.get("plan") or {}
        plan_items = plan.get("items") or []
        if plan.get("has_plan") and not plan_items and plan.get("summary"):
            rows.append({
                **base, "类型": "计划摘要", "序": "", "步骤": "",
                "内容": _clip(plan.get("summary")), "状态": str(plan.get("source") or ""),
            })
        for block in runlog.get("reasoning", {}).get("blocks") or []:
            rows.append({
                **base, "类型": "思考", "序": block.get("seq"),
                "步骤": block.get("step"), "内容": _clip(block.get("text")), "状态": "",
            })
        for index, item in enumerate(plan_items, start=1):
            rows.append({
                **base, "类型": "计划快照", "序": index, "步骤": "",
                "内容": _clip(item.get("content")), "状态": item.get("status"),
            })
        for index, approval in enumerate(runlog.get("approvals") or [], start=1):
            rows.append({
                **base, "类型": "审批", "序": index, "步骤": "",
                "内容": _clip(f"[{approval.get('tool') or ''}] {approval.get('reason') or ''}".strip()),
                "状态": approval.get("id"),
            })
    return rows


def _subagent_rows(results: EvalResults) -> list[dict[str, Any]]:
    """子 Agent 明细：每个子会话一行。

    用量取自 runlog 的 ``agents.items``（由跑批脚本的 ``子Agent明细`` 表归一化）。
    没有子 Agent 的题不产生行——不写「占位 0 行」，那张表是空的就表示没有。
    """
    rows: list[dict[str, Any]] = []
    for record in results.records:
        runlog = record.runlog or {}
        source = str((runlog.get("environment") or {}).get("source_trace") or "")
        agents = runlog.get("agents") or {}
        items = agents.get("items") or []
        parent_billable = (
            (record.metrics.billable_tokens_parent if record.metrics else None) or 0.0
        )
        for index, item in enumerate(items, start=1):
            billable = item.get("billable_tokens")
            share = ""
            if billable is not None and (parent_billable + billable) > 0:
                share = round(billable / (parent_billable + billable), 4)
            rows.append({
                "运行ID": record.run_id,
                "任务ID": record.task_id,
                "平台": record.harness,
                "子Agent序号": index,
                "子AgentID": item.get("id") or "",
                "标签": item.get("label") or "",
                "状态": item.get("status") or "",
                "耗时(秒)": item.get("seconds"),
                "输入Token": item.get("input_tokens"),
                "输出Token": item.get("output_tokens"),
                "缓存Token(读)": item.get("cached_read_tokens"),
                "总Token": item.get("total_tokens"),
                "可计费Token": billable,
                "工具调用数": item.get("tool_call_count"),
                "工具名": "、".join(item.get("tool_names") or []),
                "Skill": "、".join(item.get("skills") or []),
                "占本题可计费Token比": share,
                "采集卡相对路径": source,
                "思考块数": item.get("reasoning_block_count"),
                "思考字符数": item.get("reasoning_chars"),
                "思考轨迹": item.get("reasoning_text") or "",
            })
    return rows


def _subagent_tool_rows(results: EvalResults) -> list[dict[str, Any]]:
    """子 Agent 逐次工具调用：一次调用一行。

    取 ``agents.items[*].tool_calls``，由跑批 trace 的 ``子Agent工具调用明细``
    归一化而来。**表缺失时不产生行**——那是「未采集」，与「采到但没调工具」
    （有子会话行、无调用行）是两回事，别写占位行把两者抹平。
    """
    rows: list[dict[str, Any]] = []
    for record in results.records:
        runlog = record.runlog or {}
        source = str((runlog.get("environment") or {}).get("source_trace") or "")
        items = ((runlog.get("agents") or {}).get("items") or [])
        for sub_index, item in enumerate(items, start=1):
            for call in item.get("tool_calls") or []:
                rows.append({
                    "运行ID": record.run_id,
                    "任务ID": record.task_id,
                    "平台": record.harness,
                    "子AgentID": item.get("id") or "",
                    "子Agent标签": item.get("label") or "",
                    "子Agent序号": sub_index,
                    "调用序": call.get("seq"),
                    "工具名": call.get("name") or "",
                    "工具入参": _clip(call.get("args")),
                    "工具返回": _clip(call.get("result")),
                    "错误": _clip(call.get("error")),
                    "状态": call.get("status") or "",
                    "采集卡相对路径": source,
                })
    return rows


def _outcome_rows(results: EvalResults) -> list[dict[str, Any]]:
    """逐次调用的结果计数：父会话一行、子 Agent 一行（派生过才占行）。

    计数在 ``metrics._outcome_counts`` 里算，两行同口径。**空结果次数只计未判
    失败的调用**——同一次调用不重复进「失败」和「空结果」两个桶，所以这一列
    不等于「跑批 trace 里返回体为空的调用数」，会少几个。

    「子Agent明细是否采集」按声明数与实到数对账：``子Agent明细`` 说过每个子会话
    调了几次，逐次表若没给到同样的总数，就是没采到而不是没调用。
    """
    rows: list[dict[str, Any]] = []
    for record in results.records:
        metrics = record.metrics
        if metrics is None:
            continue
        runlog = record.runlog or {}
        source = str((runlog.get("environment") or {}).get("source_trace") or "")
        agents = runlog.get("agents") or {}
        items = agents.get("items") or []

        base = {
            "运行ID": record.run_id,
            "任务ID": record.task_id,
            "平台": record.harness,
            "重试次数(澄清轮次)": metrics.retries,
            "总耗时秒": metrics.latency_seconds,
            "可计费Token": metrics.billable_tokens,
            "采集卡相对路径": source,
        }
        rows.append({
            **base, "层级": "父会话",
            "工具调用次数": metrics.tool_calls,
            "成功次数": metrics.tool_success_count,
            "失败次数": metrics.tool_failures,
            "空结果次数": metrics.tool_empty_count,
            "同参重调次数": metrics.tool_retries,
            "成功率": metrics.tool_success_rate,
            "子Agent明细是否采集": "不适用" if not items else "",
        })
        if not items:
            continue
        declared = sum(int(i.get("tool_call_count") or 0) for i in items)
        got = sum(len(i.get("tool_calls") or []) for i in items)
        rows.append({
            **base, "层级": "子Agent合计",
            "工具调用次数": got,
            "成功次数": metrics.subagent_tool_success_count,
            "失败次数": metrics.subagent_tool_failures,
            "空结果次数": metrics.subagent_tool_empty_count,
            "同参重调次数": metrics.subagent_tool_retries,
            "成功率": (got - metrics.subagent_tool_failures) / got if got else None,
            "子Agent明细是否采集": "是" if got == declared else f"否（声明{declared}，实到{got}）",
        })
    return rows


def _rerun_columns(rerun: Any) -> dict[str, Any]:
    """重跑记录 → sheet 23 的四列。没有重跑就写 0 / 空，不写「—」。

    「0 次」是**事实**（这一格没被重发过），留空会被读成「不知道有没有重跑」；
    两者在比较平台恢复成本时是相反的结论。
    """
    if not isinstance(rerun, dict) or not rerun:
        return {"补跑次数": 0, "补跑原因": "", "补跑后可用": "", "补跑额外耗时(秒)": ""}
    count = int(rerun.get("rerun_count") or 0)
    recovered = rerun.get("recovered")
    if recovered:
        verdict = "是"
    elif str(rerun.get("action") or "") == "kept_original":
        verdict = "保留原结果"
    else:
        verdict = "否"
    reason = str(rerun.get("first_reason") or "")
    if not reason:
        reason = str(rerun.get("first_health") or "")
    return {
        "补跑次数": count,
        "补跑原因": _clip(reason),
        "补跑后可用": verdict,
        "补跑额外耗时(秒)": rerun.get("extra_seconds"),
    }


#: 一次执行的结束归因 → 中文。键与 ``runlog.classify_attempt`` 的取值一一对应。
_OUTCOME_CN = {
    "completed": "首发完成",
    "normal_recollection": "正常补采",
    "env_failure": "环境/服务故障",
    "user_interrupt": "用户中断",
    "agent_failure": "Agent 自身失败",
    "unknown": "归因证据不足",
}


def _attempt_columns(payload: Any) -> dict[str, Any]:
    """执行链（#4）→ sheet 23 的五列。

    「执行次数 1」与整列留空是两件相反的事：前者是**查过**、这一格只跑了一次；
    后者是这批产物里根本没有执行链信息（老批次）。所以拿到 ``attempts`` 就永远
    给数，只有键不存在才留空。
    """
    empty = {"执行链·执行次数": "", "执行链·最终采用": "", "执行链·采用依据": "",
             "执行链·中断分类": "", "执行链·附件清单": ""}
    if not isinstance(payload, dict):
        return empty
    chain = [item for item in (payload.get("chain") or []) if isinstance(item, dict)]
    if not chain:
        return {**empty, "执行链·执行次数": 0,
                "执行链·采用依据": "本格没有可读的原始事件流，执行链为空"}
    counts: dict[str, int] = {}
    for item in chain:
        key = str(item.get("outcome") or "unknown")
        counts[key] = counts.get(key, 0) + 1
    adopted_index = int(payload.get("adopted_index") or 0)
    adopted = chain[adopted_index - 1] if 1 <= adopted_index <= len(chain) else chain[-1]
    files: list[str] = []
    for item in (adopted.get("artifacts") or []):
        if isinstance(item, dict):
            name = str(item.get("path") or "")
            if name:
                files.append(name)
        elif item:
            files.append(str(item))
    # 阶段序列一眼看清这一格是怎么走到最后的：首发 → 正常补采 → 用户中断…
    stages = "→".join(str(item.get("stage_cn") or item.get("stage") or "?")
                     for item in chain)
    adopted_stage = str(adopted.get("stage_cn") or adopted.get("stage") or "?")
    # 只有一次执行时，「第 1 次（首发，首发）」是同一句话说两遍——写法折成一处；
    # 多次执行才需要「采用了哪一次 / 整条链怎么走的」两个信息。
    if len(chain) == 1:
        adopted_label = f"第 {adopted_index} 次（{adopted_stage}）"
    else:
        adopted_label = f"第 {adopted_index} 次（采用 {adopted_stage}；全链 {stages}）"
    return {
        "执行链·执行次数": len(chain),
        "执行链·最终采用": adopted_label,
        "执行链·采用依据": _clip(str(payload.get("selection_rule") or "")),
        "执行链·中断分类": "；".join(
            f"{_OUTCOME_CN.get(k, k)}×{v}" for k, v in counts.items()),
        "执行链·附件清单": _clip("、".join(files) if files else "（该次未记录产物清单）"),
    }


def _failure_rows(results: EvalResults, perspective: str) -> list[dict[str, Any]]:
    """首次失败与重试明细（用户第 3 项）。

    **一行一条运行**，含没有失败的：只列失败行会让"90 条里几条失败过"这个分母
    消失，而分母正是这条规则该被拿来比较的地方（平台之间比的是"失败之后的恢复
    成本"，不是"谁没失败过"）。
    """
    rows: list[dict[str, Any]] = []
    for record in results.records:
        score = record.score_for(perspective)
        if score is None:
            continue
        # 先取运行级的画像：补跑记录挂在它上面，而 ``RunScore`` 里的那份是评分当时
        # 拷过去的副本。两者通常相同，但重跑记录属于「这一格发生过什么」，以运行为准
        # 更不容易读到过期副本。
        profile = dict(record.failure_profile or score.failure_profile or {})
        if not profile:
            continue
        first = profile.get("first_failure") or {}
        recovered = profile.get("recovered")
        attempts = profile.get("attempts_to_success")
        if first and recovered:
            recovery = "已恢复"
        elif first:
            recovery = "未恢复"
        else:
            recovery = "无失败"
        rows.append({
            "运行ID": record.run_id,
            "任务ID": record.task_id,
            "平台": record.harness,
            "Direct/Dynamic": score.mode or "",
            "执行状态": str(record.metrics.status or ""),
            "Trace可见性": str(profile.get("trace_visibility") or ""),
            "工具调用总数": profile.get("call_count"),
            "失败调用数": profile.get("failed_call_count"),
            "子Agent失败调用数": profile.get("subagent_failed_call_count"),
            "是否首次失败": "是" if first else "否",
            "首次失败·第几次调用": first.get("index") if first else "",
            "首次失败·工具": first.get("tool", "") if first else "",
            "首次失败·状态": first.get("status", "") if first else "",
            "首次失败·错误": first.get("error", "") if first else "",
            # "执行几次才成功"就是这一列：从首次失败到同工具下一次成功之间的调用数。
            "恢复尝试次数": attempts if attempts is not None else "",
            "是否恢复": recovery,
            "未恢复工具": "、".join(profile.get("unrecovered_tools") or []),
            "过程扣分": score.process_penalty or "",
            "扣分说明": score.penalty_reason,
            "明细": profile.get("detail") or "",
            "采集卡相对路径": str(record.runlog.get("environment", {}).get("source_trace") or ""),
            "评分视角ID": results.diagnostics.get("perspective_ids", {}).get(perspective, perspective),
            **_rerun_columns(profile.get("rerun")),
            **_attempt_columns(record.runlog.get("attempts")),
        })
    return rows


def _listwise_rows(results: EvalResults) -> list[dict[str, Any]]:
    """逐题的相对结论（方案 §10）：一行一个比较组。

    只写关系，不写分数：``相对结论`` 是"谁优于谁"，``最优平台`` 是形成结论的评委
    认可的最优集合，``一致性`` 是评委的对齐档位（单评委为 ``single_judge``）。
    冲突 / 未决的组不产生最优平台——
    把"没结论"写成"并列"会凭空造出一个结论（§10.6），所以这里留空而不是填"—"以外
    的暗示性内容。
    """
    view = results.listwise or {}
    order = [str(entry.get("harness") or "") for entry in (view.get("scoreboard") or [])]
    rows: list[dict[str, Any]] = []
    for question in view.get("questions") or []:
        accept = {a.get("harness"): a.get("meets_minimum")
                  for a in question.get("acceptability") or []}

        def marks(flag: Any) -> str:
            return "、".join(name for name in order if accept.get(name) is flag)

        if question.get("order"):
            verdict = " > ".join("+".join(group) for group in question["order"])
        elif question.get("best"):
            verdict = "+".join(question["best"])
        else:
            verdict = "不下结论"
        rows.append({
            "任务ID": question.get("task_id", ""),
            "相对结论": verdict,
            "最优平台": "、".join(question.get("best") or []),
            "未决关系数": len(question.get("unresolved") or []),
            "达标平台": marks(True),
            "未达标平台": marks(False),
            "未决平台": "、".join(
                name for name in order if name in accept and accept.get(name) is None),
            "被阻断候选": "、".join(
                str(item.get("harness")) for item in question.get("excluded") or []),
            "一致性": question.get("alignment_cn", ""),
            "候选集合版本": question.get("candidate_set_version", ""),
        })
    if not rows:
        rows.append({
            "任务ID": "—",
            "相对结论": "本批未产出 Layer 1B 比较结果（缺 layer1b_comparison.json，"
                        "或每题合格候选不足两份）",
        })
    return rows


def _listwise_board_rows(results: EvalResults) -> list[dict[str, Any]]:
    """平台级计数：同题最优、两两胜场、最低交付线。计数不折算成分（§10.6）。"""
    view = results.listwise or {}
    pairwise = view.get("pairwise") or {}
    names = [str(entry.get("harness") or "") for entry in (view.get("scoreboard") or [])]
    rows: list[dict[str, Any]] = []
    for entry in view.get("scoreboard") or []:
        name = str(entry.get("harness") or "")
        rows.append({
            "平台": name,
            "名次": entry.get("rank"),
            "同题最优次数": entry.get("top"),
            "两两胜-负": f"{entry.get('wins', 0)}-{entry.get('losses', 0)}",
            "达标/未达标/未决": (f"{entry.get('meets_minimum', 0)}/"
                                 f"{entry.get('below_minimum', 0)}/"
                                 f"{entry.get('undecided_minimum', 0)}"),
            "被阻断": entry.get("excluded"),
            "参与组数": entry.get("compared"),
            "与其他平台胜场": "、".join(
                f"胜{other} {(pairwise.get(name) or {}).get(other, 0)}"
                for other in names if other != name),
        })
    return rows


def _dim_cn(metric_id: str) -> str:
    """维度中文名。Planning 不是维度（§12.5），单列名字免得打出裸 id。"""
    if metric_id == "L2_PLANNING":
        return "规划诊断（非维度）"
    return config.DIMENSION_CN.get(metric_id, metric_id)


def _consistency_review_rows(results: EvalResults) -> list[dict[str, Any]]:
    """相对比较与绝对评分一致性复核队列（方案 §11）。

    数据取自 Layer 1C 产物 ``results.consistency``；逐条给出异常类型、触发依据、
    严重程度与建议动作，并把同题同维的绝对分 / 来源 / Validator 上限 / 判分理由
    并排摆出来，供审核人一眼看清"相对赢家与绝对分对不上"发生在哪一维。**只陈列、
    不改分**；人工结论列留空待填。
    """
    payload = results.consistency or {}
    listwise_by_task = {
        str(q.get("task_id") or ""): q
        for q in (results.listwise or {}).get("questions") or []
    }
    records = results.records

    def _abs_cells(task_id: str, dimension: str) -> tuple[str, str, str, str]:
        parts, sources, caps, reasons = [], [], [], []
        for record in records:
            if record.task_id != task_id:
                continue
            score = record.score_for("P1")
            if score is None:
                continue
            for dim in score.dimensions:
                if dim.dimension != dimension:
                    continue
                if dim.final_score is not None:
                    parts.append(f"{record.harness}={dim.final_score}")
                if dim.ownership:
                    sources.append(f"{record.harness}:{dim.ownership}")
                if dim.validator_cap is not None:
                    caps.append(f"{record.harness}:{dim.validator_cap}")
                note = str(dim.note or dim.review_reason or "").strip()
                if note:
                    reasons.append(f"{record.harness}:{note[:80]}")
        return ("；".join(parts), "；".join(sources),
                "；".join(caps), "；".join(reasons))

    rows: list[dict[str, Any]] = []
    for verdict in payload.get("verdicts") or []:
        task_id = str(verdict.get("task_id") or "")
        dimension = str(verdict.get("dimension") or "")
        codes = list(verdict.get("anomalies") or [])
        items = [a for a in (payload.get("anomalies") or [])
                 if str(a.get("task_id") or "") == task_id
                 and str(a.get("dimension") or "") == dimension]
        candidates = sorted({str(c) for a in items for c in (a.get("candidates") or [])})
        first_action = next((str(a.get("first_action") or "").strip() for a in items
                             if str(a.get("first_action") or "").strip()), "")
        evidences = [str(a.get("evidence") or "") for a in items if a.get("evidence")]
        abs_cells, sources, caps, reasons = _abs_cells(task_id, dimension)
        question = listwise_by_task.get(task_id) or {}
        rows.append({
            "题目": task_id,
            "维度": dimension,
            "维度中文": _dim_cn(dimension),
            "相对比较组": str(verdict.get("comparison_id") or ""),
            "相对比较一致性": str(question.get("alignment_cn") or ""),
            "相对结论": _CONSISTENCY_OUTCOME_CN.get(
                str(verdict.get("outcome") or ""), str(verdict.get("business") or "")),
            "异常类型": "、".join(codes),
            "触发依据": str(verdict.get("detail") or "")[:1500],
            "严重程度": "需处理" if any(c in _REVIEW_ACTIONABLE for c in codes) else "观察",
            "建议处理动作": first_action,
            "绝对维度分（各平台）": abs_cells,
            "采用来源": sources,
            "Validator 约束": caps,
            "判分理由": reasons,
            "证据引用": "；".join(evidences)[:600],
            "人工结论（待填）": "",
            "修订理由（待填）": "",
            "受影响范围（待填）": "",
            "局部重算记录（待填）": "",
        })
        if candidates:
            rows[-1]["证据引用"] = (f"候选 {candidates}；" + rows[-1]["证据引用"]).strip("；")

    if not rows:
        summary = payload.get("summary") or {}
        if not payload:
            note = ("本批未产出 Layer 1C 一致性复核（缺 layer1c_consistency.json）")
        elif not payload.get("layer1b_sealed", True):
            note = str(payload.get("seal_reason") or "首轮相对比较未封存，本层不读取绝对分")
        elif summary.get("actionable"):
            note = (f"{summary.get('actionable')} 个待处理异常已在上面逐条列出")
        else:
            note = "本批无可行动的相对/绝对冲突（§11）：相对比较结论与绝对分一致"
        rows.append({"题目": "—", "相对结论": note})
    return rows


def _layer2_status(results: EvalResults) -> dict[str, Any]:
    return dict((results.layer_status or {}).get("layer2") or {})


def _contract_rows(results: EvalResults) -> list[dict[str, Any]]:
    """§12.1 过程合同：仍缺的合同项、缺几道题、为什么缺。

    这道表是为「功能路径 / 失败恢复为什么没有分」准备的。缺项一律留白而不是写 0：
    UNKNOWN 与 0 分是两件事，写成 0 会让读者以为 Agent 做错了。
    """
    process = _layer2_status(results)
    if not process:
        return [{"合同项": "—", "中文名": "本批未产出 Layer 2 过程质量结果",
                 "说明": "先执行 compile（生成过程合同）与 process（计算过程质量）"}]
    tasks = int(process.get("process_contract_tasks") or 0)
    rows: list[dict[str, Any]] = []
    for item in process.get("process_contract_blocked_labels") or []:
        rows.append({
            "合同项": item.get("item", ""),
            "中文名": item.get("name_cn", ""),
            "仍缺题数": item.get("tasks", 0),
            "合同题数": tasks,
            "§12.1 要求": _clip(item.get("requirement", "")),
            "需补采集字段": "、".join(item.get("evidence_fields") or []),
            "说明": "缺此项时对应子项无权威分子分母，记 UNKNOWN（不折 0）",
        })
    if not rows:
        rows.append({
            "合同项": "—",
            "中文名": "关键合同项已齐全" if process.get("process_contract_available")
                      else "未找到过程合同文件（03_compiled_assets/process_contract.json）",
            "仍缺题数": 0,
            "合同题数": tasks,
            "说明": ("T/P/V/R 具备出分条件" if process.get("process_contract_available")
                     else "先执行 compile 生成过程合同"),
        })
    rows.append({
        "合同项": "efficiency_comparability",
        "中文名": "效率可比条件",
        "仍缺题数": 0,
        "合同题数": tasks,
        "说明": ("跨平台效率不可排名：" + str(process.get("efficiency_rankable_reason") or ""))
                if process.get("efficiency_rankable") is False
                else "效率分可跨平台比较（仍须过 §12.4 第二道门）",
    })
    return rows


def _field_audit_rows(results: EvalResults) -> list[dict[str, Any]]:
    """Trace 采集覆盖（Layer 2 方案第五节）。缺字段挡住的是**维度**，不是人。"""
    audit = _layer2_status(results).get("trace_field_audit") or {}
    fields = list(audit.get("fields") or [])
    rows: list[dict[str, Any]] = []
    for field in sorted(fields, key=lambda row: (row.get("coverage", 1.0),
                                                str(row.get("field")))):
        rows.append({
            "采集字段": field.get("field", ""),
            "优先级": field.get("priority", ""),
            "覆盖率": round(float(field.get("coverage") or 0.0), 4),
            "采到条数": field.get("present_runs", 0),
            "总条数": field.get("total_runs", 0),
            "缺它挡住": "、".join(_dim_cn(d) for d in (field.get("blocks") or [])),
            "用途": field.get("purpose", ""),
        })
    if not rows:
        rows.append({"采集字段": "—", "用途": "本批未产出 Trace 字段采集覆盖（缺 process 产物）"})
    else:
        coverage = audit.get("coverage_by_priority") or {}
        rows.append({
            "采集字段": "合计",
            "用途": "；".join(f"{p} 覆盖率 {coverage[p] * 100:.1f}%"
                             for p in ("P0", "P1", "P2") if p in coverage),
        })
    return rows


def _layer2_detail(results: EvalResults) -> dict[str, Any]:
    return dict((results.layer_status or {}).get("layer2_detail") or {})


def _layer3a_detail(results: EvalResults) -> dict[str, Any]:
    return dict((results.layer_status or {}).get("layer3a_detail") or {})


def _layer3b_detail(results: EvalResults) -> dict[str, Any]:
    return dict((results.layer_status or {}).get("layer3b_detail") or {})


def _score_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (int, float)):
        return f"{value:g}"
    return str(value)


#: Layer 2 的过程状态词（§12）。与 HTML 的 ``_VALIDITY_STATUS_CN`` 逐字同表：
#: 同一份结论在 Excel 与 HTML 里必须长得一样，否则读者对表时会把"措辞不同"
#: 当成"结论不同"。UNKNOWN / HOLD 一律显式写「不折 0」，避免被读成 0 分。
_L2_STATUS_CN = {
    "PASS": "通过",
    "FAIL": "未通过",
    "UNKNOWN": "未知（记 HOLD，不折 0）",
    "HOLD": "HOLD（证据不足，不折 0）",
    "N/A": "不适用",
    "PARTIAL": "部分（按可算项加权）",
}

#: 子项状态用短词：一行里要塞 T/P 或 V/R 两个子项，长句会把列撑成一段话。
_L2_SUB_STATUS_CN = {
    "PASS": "通过",
    "FAIL": "未通过",
    "UNKNOWN": "未知",
    "HOLD": "HOLD",
    "N/A": "不适用",
    "PARTIAL": "部分",
}


def _l2_status(value: Any, *, short: bool = False) -> str:
    if value is None or value == "":
        return ""
    table = _L2_SUB_STATUS_CN if short else _L2_STATUS_CN
    return table.get(str(value), str(value))


def _bool_cn(value: Any) -> str:
    """True/False -> 是/否；缺字段写「—」。``False`` 不能被 ``or`` 吞成「—」。"""
    if value is None:
        return "—"
    if isinstance(value, str):
        return value
    return "是" if value else "否"


def _overall_note(run: dict[str, Any]) -> str:
    """总评分为什么是「—」（§12.6：三维未全部可评分就不合成总分）。

    只留一格空白，读者会以为报表漏数；原因本来就写在
    ``layer2_process_quality.json`` 的 ``notes`` 里，取出来放同一行即可。
    """
    if run.get("overall_score_0_100") is not None:
        return "已生成"
    for note in run.get("notes") or []:
        text = str(note)
        if "不生成总分" in text:
            return _clip(text)
    return "未生成：维度未全部可评分（§12.6），分项并列展示、不合成总分"


def _subitem_columns(subitems: Any) -> tuple[str, str, str]:
    """子项名 / 状态 / 分数三列同序展开，读者能一眼对上是哪个子项。

    子项分全为空（子项整体 UNKNOWN/HOLD）时写「—」而不是留一串顿号：留顿号会让人
    以为「有分数但没填」，那是另一件事（§12.6）。
    """
    items = list((subitems or {}).items())
    if not items:
        return "", "", ""
    scores = [_score_text((value or {}).get("score")) or "—" for _, value in items]
    # 逐项写「—」而不是只留一个顿号：``V N/A、R 0.6`` 三列同序对齐，
    # 空位能对上是哪个子项；写成 "、0.6" 读者分不清是 V 还是 R 没分。
    return (
        "、".join(str(key) for key, _ in items),
        "、".join(_l2_status((value or {}).get("status"), short=True) for _, value in items),
        "、".join(scores),
    )


def _official_dimension_index(
    results: EvalResults, perspective: str
) -> dict[tuple[str, str], Any]:
    """``(run_id, metric_id) -> DimensionScore``，取**该视角**的正式分口径。

    Layer 2 是视角无关的，但"是否计入正式分"必须按视角算：P1/P2 排除的维度
    不同，同一维在 P1 有分、在 P2 可能被政策排除。两份工作簿各取各的。
    """
    index: dict[tuple[str, str], Any] = {}
    for record in results.records:
        score = record.score_for(perspective)
        if score is None:
            continue
        for dimension in score.dimensions:
            index[(record.run_id, dimension.dimension)] = dimension
    return index


def _layer2_official_verdict(official: Any, final: Any) -> str:
    """「是否计入正式分」的一句话结论（不进分时要说清原因是哪一档）。"""
    if official is None:
        return "否：本题未编译该维度"
    if final is None:
        status = _STATUS_CN.get(official.score_status, official.score_status or "")
        return f"否：{status}" if status else "否：未出分"
    return "是"


def _layer2_rows(results: EvalResults, perspective: str) -> list[dict[str, Any]]:
    """Layer 2 过程质量明细（方案 §12）：一行一个 run×顶层维度。

    Planning 不是维度（§12.5），但它是题目要求的条件诊断，所以单独出一行、维度列写
    ``L2_PLANNING``／「规划诊断（非维度）」，不混进三维分里。**UNKNOWN/HOLD 留白**，
    折 0 会让读者以为 Agent 做错了。

    与 Layer 1A 的对账列（权重 / 正式分 / 来源 / 是否计入）是本表的一部分：两个
    引擎对同一个 ``metric_id`` 各有一套结论，只给一套就等于让读者自己猜哪套算数。
    """
    detail = _layer2_detail(results)
    official = _official_dimension_index(results, perspective)
    # P2 政策排除效率时，该视角的 DimensionScore 在记录 Judge 之前就被置为
    # excluded，judge_* 全空。Judge 分与视角无关，缺了就从另一视角取——
    # 否则 17 表在 P2 会显示「Judge 共识 —」，读者会以为评委没打分。
    judge_fallback = (_official_dimension_index(results, "P1")
                      if perspective != "P1" else {})
    runs = detail.get("results") or []
    # ``layer2_process_quality.json`` 可能是上一轮/另一批题留下的产物（单独跑 ``eval``
    # 时 Layer 2 阶段并不重算）。不过滤的话，17 表会混进**本批没有评分**的运行，
    # 读者会以为那些行属于本次结果。只保留当前 results.records 里的 run_id，
    # 并把"本批已评分但过程明细没覆盖"的运行显式补成一行，绝不静默省略。
    current_ids = {str(record.run_id) for record in results.records}
    stale = 0
    if current_ids:
        kept = [run for run in runs
                if str(run.get("run_id")) in current_ids]
        stale = len(runs) - len(kept)
        runs = kept
    if not runs:
        missing = sorted(current_ids)
        note = ("本批未产出可用的 Layer 2 过程质量明细（缺 05_evaluation/"
                "layer2_process_quality.json，或该文件属于另一批运行）。"
                "L2 三维因此只能取 Judge 分（judge_proxy），不补零、不折 0。")
        if stale:
            note += f"已隐藏 {stale} 条不属于本批评分的旧记录。"
        return [{"运行ID": run_id, "维度": "—", "说明": note} for run_id in missing] \
            or [{"运行ID": "—", "维度": "—", "说明": note}]
    contract_ready = ("已冻结" if detail.get("process_contract_available")
                      else "已编译·仍缺项" if detail.get("process_contract_compiled")
                      else "未编译")
    rows: list[dict[str, Any]] = []
    if stale:
        rows.append({
            "运行ID": "—", "维度": "—",
            "说明": (f"已隐藏 {stale} 条不属于本批评分的 Layer 2 旧记录"
                     f"（layer2_process_quality.json 早于本次 eval）。"
                     f"本表只列当前 {len(current_ids)} 条运行。"),
        })
    covered = {str(run.get("run_id")) for run in runs}
    for run_id in sorted(current_ids - covered):
        rows.append({
            "运行ID": run_id, "维度": "—",
            "说明": ("本批已评分，但 Layer 2 过程明细未覆盖该运行；"
                     "L2 三维按 judge_proxy 取 Judge 共识，过程分不参与合成。"),
        })
    for run in runs:
        base = {
            "运行ID": run.get("run_id", ""),
            "任务ID": run.get("task_id", ""),
            "平台": run.get("harness", ""),
            # 未生成总分时写「—」而不是留空：空白会被读成"漏数"，而 §12.6 的
            # 不生成是**结论**，紧邻的「总评分说明」写清是哪一档条件没过。
            "总评分(0-100)": ("—" if run.get("overall_score_0_100") is None
                              else run.get("overall_score_0_100")),
            "总评状态": _l2_status(run.get("score_status", "")),
            "总评分说明": _overall_note(run),
            "过程合同就绪": contract_ready,
        }
        for dim in run.get("dimensions") or []:
            sub_names, sub_status, sub_scores = _subitem_columns(dim.get("subitems"))
            metric_id = str(dim.get("metric_id") or "")
            lhs = official.get((str(run.get("run_id") or ""), metric_id))
            final = getattr(lhs, "final_score", None)
            judge_row = lhs
            if getattr(judge_row, "judge_consensus", None) is None:
                judge_row = judge_fallback.get((str(run.get("run_id") or ""), metric_id))
            judge = getattr(judge_row, "judge_consensus", None)
            process = getattr(lhs, "process_score", None)
            if process is None:
                process = getattr(judge_row, "process_score", None)
            source = getattr(lhs, "final_source", "") if lhs is not None else ""
            formula = dim.get("formula")
            rows.append({
                **base,
                "维度": metric_id,
                "维度中文": dim.get("metric_cn") or _dim_cn(metric_id),
                "状态": _l2_status(dim.get("status", "")),
                "Judge共识(0-5)": "—" if judge is None else judge,
                "J1分(0-5)": ("—" if getattr(judge_row, "judge_primary", None) is None
                              else judge_row.judge_primary),
                "J2分(0-5)": ("—" if getattr(judge_row, "judge_secondary", None) is None
                              else judge_row.judge_secondary),
                "过程分(0-5)": ("—" if dim.get("score_0_5") is None
                              else dim.get("score_0_5")),
                "过程分覆盖率": ("—" if dim.get("coverage") is None
                               else dim.get("coverage")),
                # 过程公式：符号式 + 代入值 + 得分，由 process_quality 在算分处生成。
                # 未出分时不留空，写明"没出分"以及该去看哪一列。
                "过程公式与代入": L2R.formula_text(
                    formula,
                    empty=("—（该维度过程分未出分；原因见「说明」与「状态」）"
                           if dim.get("score_0_5") is None
                           else "—（该维度未登记公式；原始分见「过程分」）")),
                "最终分(0-5)": "—" if final is None else final,
                "最终分(0-100)": L2R.dimension_total(final),
                "加权贡献(百分制)": L2R.weighted_contribution(
                    None if lhs is None else lhs.weight, final, source=source),
                "合成公式": L2R.blend_text(
                    judge=judge, process=process, final=final, source=source),
                "权重(正式分)": None if lhs is None else lhs.weight,
                "最终分来源": "" if lhs is None else _source_cn(lhs.final_source),
                "定分依据": "" if lhs is None else _clip(getattr(lhs, "note", "")),
                "是否计入正式分": _layer2_official_verdict(lhs, final),
                "跨平台可比": _bool_cn(dim.get("cross_platform_comparable")),
                "子项": sub_names,
                "子项状态": sub_status,
                "子项分": sub_scores,
                "说明": _clip(dim.get("detail", "")),
            })
        planning = run.get("planning") or {}
        if planning:
            rows.append({
                **base,
                "维度": "L2_PLANNING",
                "维度中文": "规划诊断（非维度）",
                "状态": _l2_status(planning.get("status", "")),
                # Planning 是条件诊断、不是维度（§12.5）：能填的格子都显式写「—」，
                # 不留空白——17 表此刻唯一的空白应当只剩"确实没有这一项"。
                "Judge共识(0-5)": "—",
                "J1分(0-5)": "—",
                "J2分(0-5)": "—",
                "过程分(0-5)": "—",
                "过程分覆盖率": "—",
                "过程公式与代入": "不适用（规划不是维度，不套过程公式）",
                "最终分(0-5)": "—",
                "最终分(0-100)": "—",
                "加权贡献(百分制)": "—",
                "合成公式": "不适用（规划不参与合成）",
                "子项": "—",
                "子项状态": "—",
                "子项分": "—",
                "跨平台可比": "—",
                "权重(正式分)": "—",
                "最终分来源": "不适用（非维度）",
                "定分依据": "Planning 是条件诊断，不进入九维加权（§12.5）",
                "是否计入正式分": "否：规划不是维度，不计分（§12.5）",
                "说明": _clip("；".join(planning.get("reasons") or [])
                                or planning.get("detail", "")),
            })
    return rows


def _layer3a_rows(results: EvalResults) -> list[dict[str, Any]]:
    """Layer 3A 准入门禁明细（方案 §8）：一行一条检查记录。

    ``check_status`` 是检查器自己给这份资产/流程的结论，**不是**平台得分：FAIL 说的是
    评测资产有问题（§16 的口径），所以原样呈现，也不折成任何分数。
    """
    detail = _layer3a_detail(results)
    checks = detail.get("checks") or []
    if not checks:
        return [{"检查ID": "—", "规则名": "本批未产出 Layer 3A 准入报告",
                 "修复动作": "先执行 admission（需已有 compile + trace）"}]
    rows: list[dict[str, Any]] = []
    for check in checks:
        rows.append({
            "检查ID": check.get("check_id", ""),
            "准入门": check.get("gate", ""),
            "规则名": check.get("rule_name", ""),
            "运行ID": check.get("run_id", ""),
            "任务ID": check.get("task_id", ""),
            "检查状态": check.get("check_status", ""),
            "原因码": check.get("reason_code", ""),
            "就绪动作": check.get("readiness_action", ""),
            "受影响维度": "、".join(check.get("affected_metric_ids") or []),
            "观测值": _clip(check.get("observed_value", "")),
            "修复动作": check.get("remediation", ""),
            "证据引用": "、".join(check.get("evidence_refs") or []),
        })
    return rows


def _layer3a_matrix_rows(results: EvalResults) -> list[dict[str, Any]]:
    """运行×维度证据就绪矩阵（方案 §8.3／§17）。空矩阵给一行说明，不假装读过。"""
    detail = _layer3a_detail(results)
    matrix = detail.get("metric_readiness") or {}
    harness_of = {r.run_id: r.harness for r in results.records}
    task_of = {r.run_id: r.task_id for r in results.records}
    rows: list[dict[str, Any]] = []
    for run_id in sorted(matrix):
        per_metric = matrix.get(run_id) or {}
        for metric_id in sorted(per_metric):
            rows.append({
                "运行ID": run_id,
                "任务ID": task_of.get(run_id, ""),
                "平台": harness_of.get(run_id, ""),
                "维度": metric_id,
                "维度中文": _dim_cn(metric_id),
                "就绪状态": per_metric.get(metric_id, ""),
            })
    if not rows:
        return [{"运行ID": "—", "维度": "—",
                 "就绪状态": "本批未产出逐维就绪矩阵（Layer 3A 报告缺 metric_readiness）"}]
    return rows


def _layer3b_family_rows(results: EvalResults) -> list[dict[str, Any]]:
    """Layer 3B 八类检查族的族级结论（方案 §14.1）。"""
    detail = _layer3b_detail(results)
    families = detail.get("families") or {}
    if isinstance(families, list):
        families = {str(item.get("family_id") or index): item
                    for index, item in enumerate(families)}
    rows: list[dict[str, Any]] = []
    for family_id, family in families.items():
        rows.append({
            "检查族": family.get("family_id") or family_id,
            "族名": family.get("name_cn", ""),
            "族状态": family.get("status", ""),
            "关键族": family.get("critical_for_release"),
            "受影响维度": "、".join(_dim_cn(str(m)) for m in
                                    (family.get("affected_metric_ids") or [])),
            "分数动作": family.get("score_action", ""),
            "失败影响": family.get("failure_effect", ""),
            "说明": _clip(family.get("detail", "")),
        })
    if not rows:
        return [{"检查族": "—", "族名": "本批未产出 Layer 3B 可信性报告",
                 "失败影响": "先执行 validity（需已有评测中间结果）"}]
    return rows


def _layer3b_check_rows(results: EvalResults) -> list[dict[str, Any]]:
    """Layer 3B 逐项检查（方案 §14.1）：VALID/HOLD/INVALID 原样，不改分数。"""
    detail = _layer3b_detail(results)
    checks = detail.get("checks") or []
    rows: list[dict[str, Any]] = []
    for check in checks:
        rows.append({
            "检查族": check.get("family_id", ""),
            "检查ID": check.get("check_id", ""),
            "状态": check.get("status", ""),
            "观测": _clip(check.get("observed", "")),
            "说明": _clip(check.get("detail", "")),
            "受影响维度": "、".join(check.get("affected_metric_ids") or []),
            "分数动作": check.get("score_action", ""),
            "修复动作": check.get("remediation", ""),
        })
    if not rows:
        return [{"检查族": "—", "检查ID": "—", "说明": "本批未产出 Layer 3B 逐项检查"}]
    return rows


def _layer3_release_rows(results: EvalResults) -> list[dict[str, Any]]:
    """Layer 3 总体判定与发布门禁（方案 §14.3／§16）：一行一项。

    发布条件是**与**关系：任一条不成立就整体 BLOCKED/PROVISIONAL，这里逐条列出
    证据，读者不必再去翻 JSON 才知道卡在哪一条。
    """
    status = results.layer_status or {}
    admission = status.get("layer3a") or {}
    validity = status.get("layer3b") or {}
    release = (_layer3b_detail(results).get("release") or validity.get("release") or {})
    rows: list[dict[str, Any]] = [
        {"层级": "Layer 3A", "项目": "批次准入",
         "值": str(admission.get("batch_readiness") or "未产出")},
        {"层级": "Layer 3A", "项目": "允许正式评分",
         "值": str(admission.get("allows_formal_scoring")) if admission else "未产出"},
        {"层级": "Layer 3A", "项目": "允许内部试评",
         "值": str(admission.get("allows_internal_trial")) if admission else "未产出"},
        {"层级": "Layer 3B", "项目": "总体判定",
         "值": str(validity.get("overall") or "未产出")},
        {"层级": "Layer 3B", "项目": "关键族未过",
         "值": "、".join(str(f) for f in (validity.get("critical_not_valid") or [])) or "无"},
        {"层级": "发布门禁", "项目": "状态", "值": str(release.get("status") or "未产出")},
        {"层级": "发布门禁", "项目": "降级说明",
         "值": str(release.get("degrade_note") or "")},
    ]
    for condition in release.get("conditions") or []:
        rows.append({
            "层级": "发布条件",
            "项目": str(condition.get("label") or condition.get("key") or ""),
            "值": ("成立：" if condition.get("ok") else "未成立：")
                   + str(condition.get("evidence") or ""),
        })
    families = validity.get("families") or {}
    for family_id in sorted(families) if isinstance(families, dict) else []:
        rows.append({"层级": "Layer 3B 族状态", "项目": str(family_id),
                     "值": str(families.get(family_id))})
    return rows


#: 双评判协议（方案 §11）里 J1 是主评判、J2 是辅评判。报告按这个称呼写，
#: 免得读者去猜 "J1/J2" 谁是主。
_JUDGE_ROLE_CN = {"J1": "主裁判", "J2": "辅裁判"}


def _judge_label(judge_id: str) -> str:
    role = _JUDGE_ROLE_CN.get(judge_id)
    return f"{judge_id}·{role}" if role else judge_id


def _judge_reason(output, dimension: str) -> str:
    """这位 Judge 就该维度的理由。**不返回空串**：空格子与"没给理由"长得一样，
    而这两件事在裁决时含义完全相反（见 ``_dispute_scores`` 的填充说明）。"""
    if output is None:
        return "该 Judge 本次未产出结果（输出缺失）"
    if not output.ok:
        return f"Judge输出无效：{output.error[:200]}"
    judged = output.dimensions.get(dimension)
    if judged is None:
        return "该 Judge 未就该维度给出条目（未观察到或不可评分）"
    text = str(judged.reason or "").strip()
    if text:
        # 理由若来自 ``rationale`` 回填，标注出来：读者需要知道这是原始返回里的
        # 字段、而非模型这次新写的理由（IRAB-001 那批 25 条口径）。
        if judged.reason_source and judged.reason_source != "reason":
            return f"{text}（原始字段：{judged.reason_source}）"
        return text
    if not judged.reason_source:
        # 原始返回里连理由字段都没有——与「解析漏回」是两回事，不能混为一谈。
        return f"原始输出未提供判分理由（状态：{judged.status}）"
    return f"该 Judge 未给出理由（状态：{judged.status}）"



def _judge_confidence(output, dimension: str) -> Any:
    if output is None:
        return ""
    judged = output.dimensions.get(dimension)
    return judged.confidence if judged else ""


def _hardgate_ids(record: RunRecord, _dimension: str,
                  score: RunScore | None = None) -> str:
    findings = (score.hardgate if score is not None and score.hardgate
                else record.hardgates)
    return "、".join(f"HG-{record.run_id}-{i:02d}" for i, _ in enumerate(findings, 1))


def _dispute_scores(consensus, record: RunRecord) -> dict[str, Any]:
    """``(Primary分, Secondary分, 分歧类型, 分歧幅度, 口径说明)``。

    **不做缺失侧填充。** 06 与 04 必须同口径：一位 Judge 没给有效分时，分差
    本来就不可计算，04 留空是正确语义；06 再把缺失侧补成协议采用分，就会把
    「不可计算」伪装成「两位都给了一样的分」。因此 06 只收两侧都有原始有效分
    且分差大于 0 的维度。
    """
    primary = consensus.primary_score
    secondary = consensus.secondary_score
    rule = str(getattr(consensus, "rule", "") or "")
    if rule.startswith("difference_ge_2"):
        kind = "分差超阈值"
    elif rule.startswith("difference_1"):
        kind = "轻微分歧"
    elif rule == "single_judge_scored":
        kind = "单Judge给分（分差不可计算）"
    elif rule == "judge_invalid":
        kind = "Judge输出无效（分差不可计算）"
    else:
        kind = rule or "需人工复核"

    difference = consensus.difference
    if difference is None and primary is not None and secondary is not None:
        difference = round(abs(float(primary) - float(secondary)), 2)
    return {
        "primary": primary,
        "secondary": secondary,
        "kind": kind,
        "difference": difference,
        "note": "两侧均为原始有效分，未做缺失侧填充",
    }


def _evidence_ids(evidence: Sequence[Any] | None, run_id: str,
                  dimensions: Sequence[str], limit: int = 3) -> str:
    """把 06/07 两页的「关联证据ID」接到 05_证据登记 的真实行号上。

    这两列此前一律写空串，读者在分歧页看到「主裁判 82 分、辅裁判 55 分」却
    无法一跳跳到依据；空列的代价不是不美观，而是**不可复核**。关联口径按
    维度取：分歧页取本维度，HardGate 页取该运行的 L1_CORRECTNESS /
    L1_EVIDENCE（封顶针对的是结论与证据链，不是某个过程分）。
    """
    if not evidence:
        return ""
    wanted = {str(d).upper() for d in dimensions}
    seen: set[str] = set()
    ids: list[str] = []
    for item in evidence:
        if item.run_id != run_id:
            continue
        if str(item.dimension).upper() not in wanted:
            continue
        if item.evidence_id in seen:
            continue
        seen.add(item.evidence_id)
        ids.append(item.evidence_id)
    if not ids:
        return ""
    text = "、".join(ids[:limit])
    if len(ids) > limit:
        text += f"（共 {len(ids)} 条，见 05_证据登记）"
    return text


def _dispute_rows(record: RunRecord,
                  evidence: Sequence[Any] | None = None,
                  dimensions: Iterable[str] | None = None,
                  manual_by_dimension: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """只导出**真实存在分差**的维度。

    - 入表条件不是 ``mandatory_review``：分差 1 分的维度也必须能看到；
    - 分差为 0 / 无法计算（单 Judge、Judge 无效）不入表；
    - ``dimensions`` 是 04 表实际出现的维度集合，避免 06 出现 04 根本没有的维度。
    """
    rows: list[dict[str, Any]] = []
    index = 0
    allowed = {str(d) for d in (dimensions or ())}
    for dimension, consensus in sorted(record.consensus.items()):
        if allowed and dimension not in allowed:
            continue
        primary = consensus.primary_score
        secondary = consensus.secondary_score
        if primary is None or secondary is None:
            # 分差不可计算：04 留空，06 不补、不入表。
            continue
        difference = consensus.difference
        if difference is None:
            difference = round(abs(float(primary) - float(secondary)), 2)
        if float(difference) <= 0:
            continue
        index += 1
        filled = _dispute_scores(consensus, record)
        manual = (manual_by_dimension or {}).get(dimension) or {}
        adjusted = (
            manual
            and str(manual.get("before")) != str(manual.get("after"))
        )
        rows.append({
            "裁决ID": f"ADJ-{record.run_id}-{index:02d}",
            "运行ID": record.run_id,
            "任务ID": record.task_id,
            "平台": record.harness,
            "评分维度": config.DIMENSION_CN.get(dimension, dimension),
            "Primary维度分": filled["primary"],
            "Primary理由摘要": _judge_reason(record.judge_for("J1"), dimension)[:500],
            "Secondary维度分": filled["secondary"],
            "Secondary理由摘要": _judge_reason(record.judge_for("J2"), dimension)[:500],
            "分歧类型": filled["kind"],
            "分歧幅度": filled["difference"],
            "是否超限（分差≥2）": "是" if float(filled["difference"]) >= 2 else "否",
            "分数填充说明": filled["note"],
            "关联证据ID": _evidence_ids(evidence, record.run_id, [dimension]),
            "人工裁决结果": manual.get("decision") or "待裁决",
            "是否调整维度分": "是" if adjusted else ("否" if manual else ""),
            "调整前分数": manual.get("before", consensus.score) if manual else consensus.score,
            "调整后分数": manual.get("after") if manual else "",
            "最终采用理由": manual.get("note") or consensus.review_reason,
            "审核状态": "已人工审核" if manual else "待人工审核",
            "审核日期": "",
            "规则版本": config.PROTOCOL_VERSION,
            "人工决定": manual.get("decision") or "待审核",
            # 06 是维度分歧，不是 HardGate 候选，没有 P0/P1 级别可填。
            "确认级别": "",
            "处理效果": (
                manual.get("effect") or ("已回读人工修正表" if manual else "")
            ),
            "审核人": manual.get("reviewer", ""),
            "审核备注": manual.get("note", ""),
        })
    return rows


def _hardgate_judges(finding: HardGateFinding) -> list[str]:
    """提出这条候选的 Judge。老产物没记 ``proposed_by``，从合并串还原。

    合并串的构成是固定的（``pipeline`` 里 ``"；".join(f"{jid}: {text}")``），所以
    "谁提出"这个信息一直在文本里，只是没被拆成字段——报告不该让它继续以散文形式
    躺在理由里，也不该假装两位都提了。

    确定性门禁（``deterministic``）**没有提出方**：它不是哪位裁判的判断，而是
    运行事实推出来的。写成"未标注提出方"会让人以为少记了一个字段。
    """
    if finding.deterministic:
        return []
    if finding.proposed_by:
        return [str(j) for j in finding.proposed_by]
    return sorted(set(re.findall(r"(?:^|；)(J[12]): ", str(finding.reason or ""))))


def _hardgate_judge_reason(finding: HardGateFinding, judge_id: str,
                           judges: Sequence[str]) -> str:
    """这位 Judge 自己的理由。**不返回空串**：未提出也是一条结论，写清楚比留空好。

    写"未提出该候选"而不是照抄另一位的理由——后者会让读者以为主裁判也提了这条
    HardGate，而封顶是逐条生效的，谁提的直接决定这条候选该不该算在它头上。

    确定性门禁两栏都不适用，但也不能留空（用户口径：07 页的理由列不许为空），
    所以如实写"不适用 + 为什么"，而不是编一位"未提出的裁判"。
    """
    if finding.deterministic:
        return (f"不适用：本条由确定性规则（{finding.label}）自动产出，"
                f"不是 Judge 候选；判据与证据见本行「正式裁决理由」与「关联证据ID」")
    text = str((finding.judge_reasons or {}).get(judge_id) or "").strip()
    if text:
        return text
    if judge_id not in judges:
        return (f"未提出该 HardGate 候选（{_judge_label(judge_id)} 判定不触发"
                f"「{finding.label}」）；正式结论见本行「正式裁决理由」")
    match = re.search(
        rf"(?:^|；){judge_id}: (.*?)(?=；(?:J[12]): |\Z)", str(finding.reason or ""), re.S
    )
    if match:
        text = match.group(1).strip()
        if text:
            return text
    return (f"（{_judge_label(judge_id)} 提出了该 HardGate 候选，但未提供理由文本；"
            f"请结合「触发规则」与关联证据复核）")


def _hardgate_formal_reason(finding: HardGateFinding,
                            judges: Sequence[str]) -> str:
    """正式裁决理由**不返回空串**。

    不能直接回显 ``finding.reason``：跑批时可能出现 ``J1: ；J2: ...`` 这种
    "字段有值、正文为空"的合并串，导出后看起来就是一条空白理由。这里按提出方
    逐位生成，某位没给正文时由 :func:`_hardgate_judge_reason` 给出可读兜底。

    确定性门禁是唯一例外：它**没有**逐位理由可拼（没有提出方），理由本来就只有
    一份，直接回显即可，回不出来才兜底。
    """
    if finding.deterministic:
        return (str(finding.reason or "").strip()
                or f"（{finding.label}：确定性规则自动产出，但未记录判据文本；"
                   f"请结合关联证据复核）")
    if judges:
        return "；".join(
            f"{judge_id}: {_hardgate_judge_reason(finding, judge_id, judges)}"
            for judge_id in sorted(judges)
        )
    return (str(finding.reason or "").strip()
            or f"（{finding.label} 候选未标注提出方，也未提供理由文本；请人工复核）")


def _human_decision_cn(finding: HardGateFinding) -> str:
    """把评分层的 ``pending/confirmed/rejected`` 映射到审核表枚举。"""
    decision = str(finding.human_decision or "pending").strip().lower()
    if decision == "rejected":
        return "驳回候选项"
    if decision == "confirmed":
        return "确认P0" if str(finding.level or "").upper() == "P0" else "确认P1"
    if decision in {"unresolved", "insufficient_evidence"}:
        return "证据不足待补"
    return "待审核"


def _hardgate_rows(record: RunRecord, score: RunScore,
                   evidence: Sequence[Any] | None = None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    # 逐视角读取：06/07 两份人工表的裁决可以不同，不能读共用列表。
    findings = score.hardgate or record.hardgates
    for index, finding in enumerate(findings, 1):
        judges = _hardgate_judges(finding)
        if finding.deterministic:
            # 这条不是"谁提的"，所以「提出方」写规则本身，主/辅两栏写"不适用"。
            # 把它冒充成单 Judge 提出，会让 06 页的分歧台账多出一条根本不存在的分歧。
            proposer = "系统确定性规则（非 Judge 候选，自动生效）"
        elif len(judges) >= 2:
            proposer = "、".join(judges) + "（双Judge一致）"
        elif judges:
            proposer = "、".join(judges) + "（单Judge提出）"
        else:
            proposer = str(finding.agreement or "未标注提出方")
        rows.append({
            "HardGate裁决ID": f"HG-{record.run_id}-{index:02d}",
            "运行ID": record.run_id,
            "任务ID": record.task_id,
            "平台": record.harness,
            "候选等级": finding.level,
            "触发规则": finding.label,
            "提出方": proposer,
            "Primary判断": ("不适用" if finding.deterministic
                          else ("提出" if "J1" in judges else "未提出")),
            "Primary理由": _hardgate_judge_reason(finding, "J1", judges),
            "Secondary判断": ("不适用" if finding.deterministic
                            else ("提出" if "J2" in judges else "未提出")),
            "Secondary理由": _hardgate_judge_reason(finding, "J2", judges),
            "关联证据ID": _evidence_ids(
                evidence, record.run_id, ["L1_CORRECTNESS", "L1_EVIDENCE"], limit=4),
            "人工最终裁决": finding.human_decision,
            "封顶前得分": finding.score_before if finding.score_before is not None else score.raw_score,
            "封顶后得分": finding.score_after if finding.score_after is not None else score.capped_score,
            "正式裁决理由": _hardgate_formal_reason(finding, judges),
            "裁决状态": (
                "系统自动生效（确定性规则）" if finding.deterministic
                else ("待人工裁决" if finding.human_decision == "pending"
                      else "人工裁决完成")
            ),
            "人工决定": finding.human_decision_label or _human_decision_cn(finding),
            "确认级别": (
                finding.level if finding.human_decision == "confirmed" else ""
            ),
            "处理效果": finding.human_effect or (
                "已回读人工修正表" if finding.human_decision_label else ""
            ),
            "审核人": finding.human_reviewer,
            "审核备注": finding.human_note,
        })
    return rows


def _ranking_rows(summary: list[dict[str, Any]], results: EvalResults) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for row in summary[:_MAX_RANKING_ROWS]:
        harness = row["平台"]
        group = [r for r in results.records if r.harness == harness]
        strengths, risks = _strengths_and_risks(group)
        rows.append({
            "平台": harness,
            "正式平均分": row.get("正式平均分"),
            "排名": row.get("排名"),
            "P0次数": row.get("P0数量"),
            "P1运行数": row.get("P1候选数"),
            "Direct平均分": row.get("Direct平均分"),
            "Dynamic平均分": row.get("Dynamic平均分"),
            "可评分覆盖": (
                f"{row.get('可评分运行数')}/{row.get('运行数')}"
                if row.get("运行数") else ""
            ),
            # 均值只有在知道自己对哪些题算过之后才可解释：跑满次数仍答不出来的题
            # 在 P1 口径下被剔除，那一行必须写清剔了几条、是哪几道题。
            "汇总分母": row.get("汇总分母"),
            "剔除运行数": row.get("剔除运行数"),
            "剔除题": "、".join(row.get("剔除题") or []) or "—",
            "主要优势": strengths,
            "主要风险": risks,
        })
    return rows


def _strengths_and_risks(group: Sequence[RunRecord]) -> tuple[str, str]:
    totals: dict[str, list[float]] = {}
    for record in group:
        score = record.score_for("P1") or record.score_for("P2")
        if score is None:
            continue
        for dimension in score.dimensions:
            if dimension.final_score is None:
                continue
            totals.setdefault(dimension.dimension_cn, []).append(dimension.final_score)
    if not totals:
        return "", ""
    means = {name: sum(v) / len(v) for name, v in totals.items()}
    ordered = sorted(means.items(), key=lambda item: item[1], reverse=True)
    strengths = "；".join(f"{name} {value:.1f}/5" for name, value in ordered[:2])
    risks = "；".join(f"{name} {value:.1f}/5" for name, value in ordered[-2:][::-1])
    return strengths, risks


def _layer2_reconciliation(results: EvalResults, perspective: str) -> str:
    """Layer 2 过程分与 Layer 1A 正式分对得上多少（一句话）。

    两套引擎回答的不是同一个问题：Layer 1A 用 Judge(+Validator 封顶)给"这份交付值
    多少分"，Layer 2 用过程合同从 trace 重算"过程做得好不好"。输入不同，
    结论天然可以不同。但**不同》和「数据丢了」在表上长得一模一样**，所以这里
    把差异条数写进摘要，让读者知道该去看 17 表的对账列，而不是怀疑报表漏数。
    """
    detail = _layer2_detail(results)
    runs = detail.get("results") or []
    current_ids = {str(record.run_id) for record in results.records}
    if current_ids:
        runs = [run for run in runs if str(run.get("run_id")) in current_ids]
    if not runs:
        return "本批未产出 Layer 2 明细（先执行 compile + process）"
    official = _official_dimension_index(results, perspective)
    both = only_process = only_official = neither = 0
    for run in runs:
        run_id = str(run.get("run_id") or "")
        for dim in run.get("dimensions") or []:
            metric_id = str(dim.get("metric_id") or "")
            has_process = dim.get("score_0_5") is not None
            lhs = official.get((run_id, metric_id))
            has_official = getattr(lhs, "final_score", None) is not None
            if has_process and has_official:
                both += 1
            elif has_process:
                only_process += 1
            elif has_official:
                only_official += 1
            else:
                neither += 1
    return (
        f"L2 三维：Judge 与过程分都有、按 50/50 合成 {both} 个 run×维度；"
        f"只有过程分、Judge 未给分 {only_process} 个；"
        f"只有 Judge 分、过程合同不足以出分 {only_official} 个"
        f"（按 judge_proxy 代理，报告已标注）；两边都没有 {neither} 个。"
        "逐项并排见 17 表的「Judge共识 / 过程分 / 过程公式与代入 / 最终分 / 合成公式」五列。"
    )


def _unscorable_weight_note(results: EvalResults) -> str:
    """Which dimensions could not be scored, and how much weight that is.

    This belongs in the summary rather than only in ``可评分权重``: a reader who
    sees a platform at 55 needs to know that 40 of the 100 points were never on
    the table, or the number reads as a verdict on the whole task instead of on
    the part of it that could be measured.
    """
    counts: dict[str, int] = {}
    weights: dict[str, set[float]] = {}
    for record in results.records:
        score = record.score_for("P1")
        if score is None:
            continue
        for dimension in score.dimensions:
            if dimension.score_status in {"not_applicable", "excluded_by_policy"}:
                continue
            # The same dimension carries a different weight on different
            # scorecards -- correctness is 40 on ARCH-DATA and 25 on ARCH-SCREEN
            # -- so a single number here would be wrong for some of the runs it
            # claims to summarise.
            weights.setdefault(dimension.dimension_cn, set()).add(float(dimension.weight))
            if dimension.final_score is None:
                counts[dimension.dimension_cn] = counts.get(dimension.dimension_cn, 0) + 1
    if not counts:
        return "无；所有适用维度均产出分数"
    total = len(results.records)
    return "；".join(
        f"{name} {count}/{total} 次运行不可评分（权重 {weight_range(weights.get(name) or set())}）"
        for name, count in sorted(counts.items(), key=lambda kv: -kv[1])
    )


def _summary_rows(results: EvalResults, perspective: str,
                  summary: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # Pick the leader by its recorded rank rather than by list position, so the
    # header cannot disagree with the ranking sheet if the ordering ever drifts.
    ranked = [r for r in summary if r.get("正式平均分") is not None]
    best = min(ranked, key=lambda r: r.get("排名") or 999) if ranked else None
    scored = [
        r for r in results.records
        if (r.score_for(perspective) is not None
            and r.score_for(perspective).raw_score is not None)
    ]
    # 「待人工裁决」与「确定性门禁已生效」必须分开数：前者是**待办**（分还是未
    # 封顶的原始分），后者是**结论**（分已经按规则封顶）。两者内部共用
    # ``pending_adjudication`` 这个状态串，混在一起数会让摘要上出现一条永远
    # 消不掉的"待裁决"——而实际上没人需要裁决。
    pending = [
        r for r in results.records
        if (r.score_for(perspective) is not None
            and r.score_for(perspective).result_status == "pending_adjudication"
            and not _auto_gate_only(r.score_for(perspective)))
    ]
    auto_gates = [
        r for r in results.records
        if (r.score_for(perspective) is not None
            and _auto_gate_only(r.score_for(perspective)))
    ]
    harnesses = sorted({r.harness for r in results.records})
    tasks = sorted({r.task_id for r in results.records})
    standing = "｜".join(
        f"{row['平台']} {row['正式平均分']}（第{row['排名']}）"
        for row in sorted(ranked, key=lambda r: r.get("排名") or 999)
    )
    gates = "；".join(
        f"{row['平台']} P0={row.get('P0数量')}，P1={row.get('P1候选数')}"
        for row in sorted(summary, key=lambda r: r["平台"])
    )
    manual = (results.diagnostics or {}).get("人工修正")
    return [
        {"项目": "报告标题", "值": PERSPECTIVE_TITLE[perspective]},
        {"项目": "测评范围", "值": (
            # 题集名取自题卡总览页的标题（``Question.original_suite``）。写死
            # "Smoke12" 会让 ARCH 批次的报告在最显眼的一行上自称是另一套题集。
            f"{_suite_name(results)}，{len(tasks)} 道题 × {'/'.join(harnesses)}，"
            f"共 {len(results.records)} 次运行（题集：{results.batch_id}）"
        )},
        {"项目": "批次时点 run_as_of", "值": results.batch_as_of},
        {"项目": "生成时间", "值": results.generated_at},
        {"项目": "正式总分", "值": standing},
        {"项目": "HardGate", "值": (
            gates + "（人工裁决已回读：确认 P0 归零、确认 P1 封顶 59；见 06/07 页）"
            if manual
            else (gates + "（均为候选；未获人工确认前不封顶，见 06/07 页）"
                  if pending else gates)
        )},
        {"项目": "待人工裁决运行数", "值": (
            f"{len(pending)}/{len(results.records)}"
            + "（HardGate 候选未确认前，正式分等于未封顶的原始分，排名为待裁决口径）"
            if pending else "0"
        ) + (f"；另有 {len(auto_gates)} 条按确定性门禁当场生效"
             f"（{config.HARDGATE_TIMEOUT_LABEL}，见 07 页「裁决状态」列为"
             "『系统自动生效』的行）" if auto_gates else "")},
        {"项目": "核心结论1", "值": (
            f"{best['平台']} 以 {best['正式平均分']} 居首。" if best else "无可评分平台。"
        )},
        {"项目": "核心结论2", "值": "空缺维度保持不可评分，不按 0 分填充；正式分为按实际可评分权重归一的"
                                    "条件分，故不同平台的可评分权重不同时，分数不可直接横向比较。"},
        {"项目": "不可评分维度", "值": _unscorable_weight_note(results)},
        *([{"项目": "不可评分原因", "值": note}] if (note := gold_scope_note(results)) else []),
        {"项目": "Layer 2 与正式分", "值": _layer2_reconciliation(results, perspective)},
        {"项目": "评分卡", "值": "ARCH 9 维度（correctness/coverage/evidence/research_quality/"
                              "deliverable/multi_turn/functional_path/failure_recovery/efficiency）"},
        {"项目": "双 Judge 模型", "值": "、".join(
            f"{b.get('judge_id')}={b.get('resolved')}" for b in results.judge_bindings
        )},
        {"项目": "Judge 提示词版本", "值": results.prompt_version},
        {"项目": "协议版本", "值": config.PROTOCOL_VERSION},
        {"项目": "效率公式", "值": config.EFFICIENCY_FORMULA_ID},
        {"项目": "归一化规则", "值": results.diagnostics.get("normalization", {}).get(perspective, "")},
        {"项目": "阅读指引", "值": "管理层看 01-03；复核看 04/06/07；证据摘录在 05，明细只引用证据ID。"},
    ]


def _audit_rows(results: EvalResults, perspective: str) -> list[dict[str, Any]]:
    rows = [{"项目": key, "值": value} for key, value in results.diagnostics.items()
            if not isinstance(value, (dict, list))]
    for key, value in (results.diagnostics.get("versions") or {}).items():
        rows.append({"项目": key, "值": value})
    denominator = results.diagnostics.get("运行分母") or {}
    if denominator:
        rows.append({
            "项目": "运行分母",
            "值": (f"计划 {denominator.get('计划任务数')} = 有效 {denominator.get('有效数')}"
                   f" + 受限 {denominator.get('受限数')} + 失败 {denominator.get('失败数')}"
                   f"（实际运行 {denominator.get('实际运行数')}；"
                   f"恒等 {'成立' if denominator.get('分母一致') else '不成立'}）"),
        })
        for item in denominator.get("单列清单") or []:
            rows.append({
                "项目": f"单列运行·{item.get('分类')}·{item.get('run_id')}",
                "值": item.get("原因", ""),
            })
    # 本批生效的配置逐项落表。配置文件的全部价值就在于「这批用的什么」能查——
    # 只把配置写进控制台，三个月后回头核对时就得靠记忆。这里是逐键展开，不是
    # 把整个 dict 塞进一格：一格塞不下，也没法按项目筛。
    for key, value in (results.diagnostics.get("配置") or {}).items():
        rendered = ("；".join(f"{k}={v}" for k, v in value.items())
                    if isinstance(value, dict) else _fmt(value))
        rows.append({"项目": f"配置·{key}", "值": rendered})
    rows.extend([
        {"项目": "视角", "值": PERSPECTIVE_TITLE[perspective]},
        {"项目": "测评批次", "值": results.batch_id},
        {"项目": "批次时点", "值": results.batch_as_of},
        {"项目": "生成时间", "值": results.generated_at},
        {"项目": "Judge 提示词版本", "值": results.prompt_version},
        {"项目": "Judge 模型绑定", "值": "；".join(
            f"{b.get('judge_id')}({b.get('family')}) → {b.get('resolved')} "
            f"[{b.get('resolution')}]"
            for b in results.judge_bindings
        ) or "未绑定"},
    ])
    # 取数边界随报告落盘：读者拿到 Excel 就能核对「这一层的分有没有读不该读的
    # 东西」，不必回查方案正文。与 HTML 同一份常量，避免两处口径漂移。
    for name, reads, avoids in SCORING_INPUTS:
        rows.append({"项目": f"评分输入·{name}", "值": f"读：{reads}｜边界：{avoids}"})
    for note in results.notes:
        rows.append({"项目": "限制与说明", "值": note})
    if note := gold_scope_note(results):
        rows.append({"项目": "限制与说明", "值": note})

    # 正确性用哪一份 Gold 判，是「这个分该信到什么程度」的一部分，所以逐条落进
    # 审计表而不是只塞进限制说明：限制说明是人读的一句，审计表要能逐字段查。
    gold = results.diagnostics.get("Gold对照") or {}
    if gold:
        rows.append({"项目": "正确性Gold口径",
                     "值": f"{gold.get('口径')}（生效：{gold.get('生效')}）"})
        if gold.get("动态Gold题数"):
            rows.append({"项目": "动态Gold来源", "值": (
                f"{gold.get('动态Gold来源harness') or config.GOLD_HARNESS} / 模型 "
                f"{gold.get('动态Gold来源模型') or '未标注'} / 基准日 "
                f"{gold.get('动态Gold基准日') or '未标注'} / {gold['动态Gold题数']} 题"
                f"（{'、'.join(gold.get('动态Gold') or [])}）/ 目录 "
                f"{gold.get('来源目录') or '—'}"
            )})
        if gold.get("独立重拓Gold题数"):
            rows.append({"项目": "独立重拓Gold",
                         "值": f"{gold['独立重拓Gold题数']} 题（"
                               + "、".join(gold.get("独立重拓Gold") or []) + "）"})
        for task_id, why in sorted((gold.get("未生成的动态Gold") or {}).items()):
            rows.append({"项目": f"动态Gold缺口·{task_id}", "值": why})

    control = results.diagnostics.get("控制条件") or {}
    pins = control.get("模型钉住") or {}
    for harness, labels in sorted((control.get("各平台观测到的后端模型") or {}).items()):
        rows.append({
            "项目": f"控制条件·{harness} 后端模型",
            "值": "、".join(f"{model} ×{count}" for model, count in sorted(labels.items()))
                   + (f"（跑批钉住 {pins[harness]}）" if pins.get(harness) else ""),
        })
    for item in control.get("与配置不一致") or []:
        rows.append({
            "项目": f"控制条件·{item.get('平台')} 不一致",
            "值": f"观测 {'、'.join(item.get('观测到') or [])} ≠ 声明 {item.get('配置声明')}",
        })
    for item in control.get("已知限制") or []:
        rows.append({
            "项目": f"已知限制·{item.get('id')}",
            "值": item.get("text", ""),
        })
    status = results.layer_status or {}
    if status.get("layer3a"):
        rows.append({"项目": "Layer 3A 准入",
                     "值": str(status["layer3a"].get("batch_readiness") or "")})
    if status.get("layer2"):
        layer2 = status["layer2"]
        ready = int(layer2.get("process_contract_scoring_ready") or 0)
        tasks = int(layer2.get("process_contract_tasks") or 0)
        rows.append({"项目": "Layer 2 过程质量",
                     "值": f"效率 {layer2.get('scored_efficiency', 0)}/{layer2.get('runs', 0)}；"
                           f"T/P/V/R 可评分 {ready}/{tasks}"
                           + ("" if layer2.get("process_contract_available")
                              else "（过程合同缺项，功能路径/失败恢复记 UNKNOWN，不折 0）"
                                   if layer2.get("process_contract_compiled")
                                   else "（过程合同未编译，功能路径/失败恢复记 UNKNOWN）")})
        reason = str(layer2.get("efficiency_rankable_reason") or "")
        if layer2.get("efficiency_rankable") is False and reason:
            rows.append({"项目": "Layer 2 效率可比", "值": reason})
        for item in layer2.get("process_contract_blocked_labels") or []:
            rows.append({
                "项目": f"Layer 2 缺合同项·{item.get('name_cn') or item.get('item')}",
                "值": f"缺 {item.get('tasks', 0)}/{tasks} 道题；{item.get('requirement', '')}",
            })
        audit = layer2.get("trace_field_audit") or {}
        coverage = audit.get("coverage_by_priority") or {}
        if coverage:
            rows.append({
                "项目": "Layer 2 Trace 采集覆盖",
                "值": "；".join(f"{p} {coverage[p] * 100:.1f}%"
                               for p in ("P0", "P1", "P2") if p in coverage)
                      + f"（{audit.get('runs', 0)} 条 runlog）",
            })
        blocked_dims = audit.get("blocked_dimensions") or {}
        if blocked_dims:
            rows.append({
                "项目": "Layer 2 缺字段挡住的维度",
                "值": "、".join(f"{_dim_cn(dim)} {int(count)} 条"
                               for dim, count in sorted(blocked_dims.items())),
            })
    if status.get("layer3b"):
        layer3b = status["layer3b"]
        rows.append({"项目": "Layer 3B 可信性", "值": str(layer3b.get("overall") or "")})
        # 两种状态的性质不同，写成一行免得读者把"检查器没过"读成"平台分数低"。
        rows.append({
            "项目": "门禁状态释义",
            "值": "检查器的 FAIL 指评测资产/流程有问题，不等于 Agent 得低分；"
                  "HOLD 是评分采信状态，不等于该指标得零分；"
                  "各项未产出时一律写「未产出」，不折 0 分",
        })
        release = layer3b.get("release") or {}
        if release:
            rows.append({
                "项目": "发布门禁",
                "值": " ".join(filter(None, [str(release.get("status") or ""),
                                            str(release.get("degrade_note") or "")])),
            })
    penalised = [
        r for r in results.records
        if r.score_for(perspective) is not None
        and (r.score_for(perspective).process_penalty or 0) > 0
    ]
    first_failed = [
        r for r in results.records
        if (r.failure_profile or {}).get("first_failure")
    ]
    rows.append({
        "项目": "过程扣分·首次失败",
        "值": (f"{len(first_failed)}/{len(results.records)} 条运行出现过首次失败，"
               f"其中 {len(penalised)} 条按档位扣分，合计 "
               f"{round(sum((r.score_for(perspective).process_penalty or 0) for r in penalised), 2):g} 分；"
               f"档位表来自 config.FIRST_FAILURE_PENALTY（"
               f"{'已审批' if config.FIRST_FAILURE_PENALTY_APPROVED else '未审批缺省值'}）；"
               "Trace 可见性不足时不下判断、不扣分（不可观测不等于没失败）"),
    })
    for note in (results.listwise or {}).get("notes") or []:
        rows.append({"项目": "相对比较说明", "值": note})
    # 成本口径也进审计页：金额「能不能复算、按哪一版价目算的」属于「这个数该信到
    # 什么程度」的一部分。逐笔明细在「26_成本总账」，单价表在「27_单价表」。
    payload = (results.diagnostics or {}).get("评测成本") or {}
    judges = payload.get("judges") or []
    gold = UC.price_gold(payload.get("gold") or {})
    harness = UC.collect_harness(results.records or ())
    rate = float(payload.get("usd_cny") or config.USD_TO_CNY_RATE)
    cost_totals = UC.totals_for(judges, gold, harness, rate)
    batch = (UC.harness_ledger(results.records or ()).get("totals") or {})
    rows.append({
        "项目": "成本·跑批（重算 / 记录 / 差异）",
        "值": (f"{_fmt(batch.get('cost'))} / {_fmt(batch.get('recorded_cost'))} / "
               f"{_fmt(batch.get('cost_delta'))} CNY；{int(batch.get('runs') or 0)} 次运行；"
               "两套算法差值应为 0，逐平台算式与单价依据见「26_成本总账」"),
    })
    grand_rows = "；".join(
        f"{currency} {_fmt(amount)}"
        for currency, amount in sorted((cost_totals.get("grand") or {}).items())
    )
    rows.append({
        "项目": "成本·全部模型成本（跑批 + 评委 + 动态 Gold）",
        "值": (grand_rows or "未产出") + (
            f"；折人民币 {_fmt((cost_totals.get('grand_cny') or {}).get('CNY'))}"
            f"（1 USD = {rate:g} CNY，仅用于给出量级，权威口径是分币种金额）"
        ),
    })
    rows.append({
        "项目": "成本·单价来源",
        "值": "配置文件 [pricing]：跑批侧 default + 逐模型；评测侧 [pricing.judge]。"
              "本批实际生效的每一档单价见「27_单价表」；成本只按 token 单价估算，"
              "不含工具调用、数据供应商、网络与机器成本",
    })
    return rows


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

#: 成本总账里「留痕」三列的口径说明，逐行跟着金额走，不让读者去猜。
_COST_TRACE_NOTE = (
    "「记录成本」= 同一批 run 已落盘的 cost_cny 之和（由 metrics.estimate_cost 独立算出）；"
    "「差异」= 本表重算 − 记录成本，应为 0（亚分级零头来自逐 run 四舍五入）；"
    "差异非零说明两套算法之一被动过，引用金额前必须查清。"
)


def _money_text(amount: Any, currency: str) -> str:
    try:
        value = float(amount or 0)
    except (TypeError, ValueError):
        return ""
    symbol = {"CNY": "¥", "USD": "$"}.get(currency, "")
    return f"{symbol}{value:,.4f}"


def _cost_rows(results: EvalResults) -> list[dict[str, Any]]:
    """26_成本总账：跑批（父/子）+ 评委 + 动态 Gold + 各段合计 + 口径说明。"""
    payload = (results.diagnostics or {}).get("评测成本") or {}
    judges = payload.get("judges") or []
    gold = UC.price_gold(payload.get("gold") or {})
    harness = UC.collect_harness(results.records or ())
    ledger = UC.harness_ledger(results.records or ())
    rate = float(payload.get("usd_cny") or config.USD_TO_CNY_RATE)
    totals = UC.totals_for(judges, gold, harness, rate)
    rows: list[dict[str, Any]] = []

    def _side_row(target: str, row: Mapping[str, Any], side: Mapping[str, Any]) -> dict[str, Any]:
        child_total = (row.get("child") or {}).get("total_raw")
        return {
            "口径": "跑批",
            "对象": f"{row.get('harness')}·{target}",
            "模型": row.get("model"),
            "单价依据": row.get("price_key"),
            "运行/调用数": row.get("runs"),
            # 采集卡原值。子 Agent 的量出自「子AgentToken」列，父会话的是「总Token」列。
            "原生输入Token": side.get("input_raw"),
            "原生缓存读Token": side.get("cached"),
            "原生输出Token": side.get("output"),
            "原生总Token": side.get("total_raw"),
            "原生子AgentToken": child_total if target == "父会话" else None,
            "计费Fresh输入": side.get("fresh"),
            "计费缓存命中": side.get("cached"),
            "计费输出": side.get("output"),
            "计费可计费Token": side.get("billable"),
            "输入费": side.get("cost_fresh"),
            "缓存费": side.get("cost_cached"),
            "输出费": side.get("cost_output"),
            "成本": side.get("cost"),
            "币种": row.get("currency") or "CNY",
            "说明": (
                "原生三列与采集卡逐格一致；计费 Fresh 见下方口径说明"
                "（平台把缓存算不算进「输入」的口径不同）；可计费 = Fresh 输入 + 输出"
                if target == "父会话" else
                "原生总Token 与采集卡「子AgentToken」列整批求和一致（含缓存命中）"
            ),
        }

    for row in ledger.get("platforms") or []:
        rows.append(_side_row("父会话", row, row.get("parent") or {}))
        rows.append(_side_row("子Agent", row, row.get("child") or {}))

    # 平台合计：把「重算 / 记录 / 差异」三列放齐，并在说明里给出代入数字的算式。
    for row in ledger.get("platforms") or []:
        rows.append({
            "口径": "跑批·平台合计",
            "对象": row.get("harness"),
            "模型": row.get("model"),
            "单价依据": row.get("price_key"),
            "运行/调用数": row.get("runs"),
            "原生总Token": (row.get("parent") or {}).get("total_raw"),
            "原生子AgentToken": (row.get("child") or {}).get("total_raw"),
            "计费可计费Token": (
                float((row.get("parent") or {}).get("billable") or 0)
                + float((row.get("child") or {}).get("billable") or 0)
            ),
            "成本": row.get("cost"),
            "币种": "CNY",
            "记录成本": row.get("recorded_cost"),
            "差异": row.get("cost_delta"),
            "说明": f"{row.get('formula') or ''}。{_COST_TRACE_NOTE}",
        })
    batch_totals = ledger.get("totals") or {}
    rows.append({
        "口径": "跑批·合计",
        "对象": f"各被测平台（{int(batch_totals.get('runs') or 0)} 次运行，父会话 + 子 Agent）",
        "运行/调用数": batch_totals.get("runs"),
        "原生总Token": batch_totals.get("total_raw"),
        "原生子AgentToken": (batch_totals.get("child") or {}).get("total_raw"),
        "计费Fresh输入": (batch_totals.get("parent") or {}).get("fresh"),
        "计费缓存命中": (batch_totals.get("parent") or {}).get("cached"),
        "计费输出": (batch_totals.get("parent") or {}).get("output"),
        "计费可计费Token": batch_totals.get("billable"),
        "成本": batch_totals.get("cost"),
        "币种": "CNY",
        "记录成本": batch_totals.get("recorded_cost"),
        "差异": batch_totals.get("cost_delta"),
        "说明": (f"父会话与子 Agent 的原始总Token 分别为 "
                 f"{int((batch_totals.get('parent') or {}).get('total_raw') or 0):,} 与 "
                 f"{int((batch_totals.get('child') or {}).get('total_raw') or 0):,}，"
                 "与三份采集卡逐格一致。**本表「成本」列不可整列相加**：跑批分行是父/子"
                 "各自的钱，跑批·平台合计行是该平台父+子的钱，两者会重复。整批合计看本行。"
                 f"{_COST_TRACE_NOTE}"),
    })

    # --- 评测侧：评委与动态 Gold -----------------------------------------
    for item in judges:
        tokens = item.get("tokens") or {}
        parts = UC.usage_cost_components(tokens, str(item.get("model") or ""))
        unpriced = parts is None
        rows.append({
            "口径": "评测·评委",
            "对象": item.get("judge_id"),
            "模型": item.get("model"),
            "单价依据": (parts or {}).get("price_key") or "",
            "运行/调用数": item.get("calls"),
            "计费Fresh输入": tokens.get("input_tokens"),
            "计费缓存命中": tokens.get("cached_tokens"),
            "计费输出": tokens.get("output_tokens"),
            "计费可计费Token": (parts or {}).get("billable")
                                or (float(tokens.get("input_tokens") or 0)
                                    + float(tokens.get("output_tokens") or 0)),
            "输入费": (parts or {}).get("fresh_cost"),
            "缓存费": (parts or {}).get("cached_cost"),
            "输出费": (parts or {}).get("output_cost"),
            "成本": (parts or {}).get("total"),
            "币种": (parts or {}).get("currency") or "",
            "说明": (
                f"未匹配价格表：{item.get('model')}（token 已记录，成本未计入，"
                "需在配置 [pricing.judge] 补单价）" if unpriced else
                f"用量来自网关回报的 usage（原生总Token 见成本页），"
                "调用次数 = 已落盘的 JudgeOutput / 比较 Judge 逐条计数；"
                "命中缓存时 usage 是首次调用的用量重放，不代表又产生一笔账单"
            ),
        })
    if gold.get("runs") or gold.get("tokens"):
        gold_tokens = gold.get("tokens") or {}
        parts = UC.usage_cost_components(gold_tokens, str(gold.get("model") or ""))
        rows.append({
            "口径": "评测·动态Gold",
            "对象": f"动态 Gold（生成者 {gold.get('harness') or config.GOLD_HARNESS}）",
            "模型": gold.get("model"),
            "单价依据": (parts or {}).get("price_key") or "、".join(gold.get("price_keys") or []),
            "运行/调用数": gold.get("runs"),
            # Gold 来自 Claude trace，原生列就是那份采集卡上的数（输入/缓存读/输出/总）。
            "原生输入Token": gold_tokens.get("input_tokens"),
            "原生缓存读Token": gold_tokens.get("cached_tokens"),
            "原生输出Token": gold_tokens.get("output_tokens"),
            "原生总Token": gold_tokens.get("total_tokens"),
            "计费Fresh输入": gold_tokens.get("input_tokens"),
            "计费缓存命中": gold_tokens.get("cached_tokens"),
            "计费输出": gold_tokens.get("output_tokens"),
            "计费可计费Token": (parts or {}).get("billable")
                                or (float(gold_tokens.get("input_tokens") or 0)
                                    + float(gold_tokens.get("output_tokens") or 0)),
            "输入费": (parts or {}).get("fresh_cost"),
            "缓存费": (parts or {}).get("cached_cost"),
            "输出费": (parts or {}).get("output_cost"),
            "成本": (parts or {}).get("total"),
            "币种": (parts or {}).get("currency")
                    or next(iter(gold.get("cost") or {}), ""),
            "说明": (
                ("本段是按当前价目补算的（采集时表里还没有这个后端模型）："
                 + str(gold.get("formula") or "") + "。")
                if gold.get("repriced") else
                "Gold 生成者与三个被测平台同题同刻作答；它花在跑批阶段的 token 记在评测账上"
            ),
        })

    # --- 各段合计 --------------------------------------------------------
    labels = (
        ("harness", "跑批合计"),
        ("judges", "评委合计"),
        ("gold", "动态Gold合计"),
        ("evaluation", "评测侧合计（评委 + Gold）"),
        ("grand", "全部合计（原币种并列）"),
        ("grand_cny", f"全部折人民币（1 USD = {rate:g} CNY）"),
    )
    for key, label in labels:
        for currency, amount in sorted((totals.get(key) or {}).items()):
            rows.append({
                "口径": "合计",
                "对象": label,
                "成本": amount,
                "币种": currency,
                "说明": ("分币种金额是权威口径" if key != "grand_cny" else
                         "仅用于回答「这一批大概花了多少钱」，不用于对外报价"),
            })

    # --- 口径与留痕说明 ---------------------------------------------------
    rows.append({
        "口径": "说明",
        "对象": "Token 口径",
        "说明": "「原生」列 = 各平台采集卡上的原值，逐格核对得起来；「计费」列 = 按计费"
                "口径的拆分：Codex 的「输入Token」已含缓存命中，故 计费Fresh = 输入 − "
                "缓存读；其余平台报的是净输入、缓存读单列，故 计费Fresh 取输入原值"
                "（逐题各自判定，不按整批求和后一刀切）。可计费 = Fresh 输入 + 输出；"
                "成本 = Fresh×输入价 + 缓存×缓存价 + 输出×输出价（元/百万 tokens）。",
    })
    for note in UC.notes_for(judges, gold, harness, rate):
        rows.append({"口径": "说明", "对象": "成本口径", "说明": note})
    for note in results.notes:
        if "成本" in note or "Token" in note or "token" in note:
            rows.append({"口径": "说明", "对象": "本批限制", "说明": note})
    return rows


def _price_rows(results: EvalResults) -> list[dict[str, Any]]:
    """27_单价表：本批实际生效的每一档单价（跑批侧 + 评测侧 + 汇率）。"""
    payload = (results.diagnostics or {}).get("评测成本") or {}
    rate = float(payload.get("usd_cny") or config.USD_TO_CNY_RATE)
    rows: list[dict[str, Any]] = []
    fallback = config.HARNESS_PRICE_FALLBACK
    rows.append({
        "口径": "跑批·兜底行", "模型/键": "[pricing.harness.default]",
        "输入": fallback.get("input"),
        "缓存命中": fallback.get("input_cached", fallback.get("cached_input")),
        "输出": fallback.get("output"),
        "币种": fallback.get("currency") or "CNY",
        "说明": "没在下面逐模型表里单列的模型一律按这一行计价",
    })
    for model, row in config.HARNESS_MODEL_PRICES.items():
        rows.append({
            "口径": "跑批·逐模型", "模型/键": model,
            "输入": row.get("input"),
            "缓存命中": row.get("input_cached", row.get("cached_input")),
            "输出": row.get("output"),
            "币种": row.get("currency") or "CNY",
            "说明": "键按模型名匹配（忽略大小写与 _ - . 空格，互为子串也算命中）",
        })
    for model, row in config.EVAL_MODEL_PRICES.items():
        cached = row.get("cached_input")
        rows.append({
            "口径": "评测·评委/Gold", "模型/键": model,
            "输入": row.get("input"),
            "缓存命中": cached,
            "输出": row.get("output"),
            "币种": row.get("currency") or "CNY",
            "说明": ("未提供缓存命中价：缓存 token 按输入价计，成本页会标注该假设"
                     if cached is None else "按报价币种记账，不折算"),
        })
    rows.append({
        "口径": "汇率", "模型/键": "usd_to_cny",
        "输入": rate,
        "说明": "只用于成本总账「全部折人民币」那一行，不参与评分、不改写分币种金额",
    })
    used = set()
    for row in (UC.harness_ledger(results.records or ()).get("platforms") or []):
        for key in str(row.get("price_key") or "").split("、"):
            if key:
                used.add(key)
    rows.append({
        "口径": "本批实际命中", "模型/键": "、".join(sorted(used)) or "兜底行",
        "说明": "跑批侧本批实际用来算钱的价目行；出处见「26_成本总账」的单价依据列",
    })
    return rows


#: 单份工作簿里三个结果视角各自读哪一套评分网格：``P0``/``P1`` 读全维网格
#: （含执行效率），``P2`` 读去掉执行效率的那一套。与 ``three_views`` 的定义一致。
VIEW_GRID: tuple[tuple[str, str], ...] = (("P0", "P1"), ("P1", "P1"), ("P2", "P2"))

#: 内容**随视角变化**的 sheet。其余 sheet 三视角逐字节相同，单份工作簿里只发一次，
#: 免得同一份证据、同一份成本在文件里出现三遍。
VIEW_SHEETS = frozenset({
    "01_发布摘要", "02_平台排名", "03_逐题正式分", "04_双Judger逐维度明细",
    "06_分歧与人工裁决", "07_HardGate裁决", "09_版本与审计",
    "18_Layer2过程质量", "24_失败与重试明细",
})


def _report_emit_context(results: EvalResults):
    """题面／来源题集／题号三张查表。单份与每视角一份两种工作簿共用。"""
    # 题面查表：给缺题面的 sheet 插一列（用户第 4 项，人阅版要求）。
    queries = {
        q.task_id: q.query for q in (results.questions or {}).values()
    }
    # 来源题集查表：合并评测时用来回答「这一行出自哪一份题集」。只有一份题集时
    # 这张表什么都不做（``enabled=False``），既有版式逐字不变。
    sources = {
        q.task_id: q.source_testset for q in (results.questions or {}).values()
    }
    multi_testset = len({name for name in sources.values() if name}) > 1
    # 题号查表：任务ID -> ``qNN``（跑批序号）。与 ``queries`` 同一个来源，
    # 用户第 1 项要的就是「任务ID 旁边那个序号」。
    seqs = seq_index(results, list(queries))
    return queries, sources, multi_testset, seqs


def _make_emit(workbook: Workbook, queries, sources, multi_testset, seqs):
    """返回往 ``workbook`` 里加一张表的 ``emit``。"""

    def emit(title: str, columns: Sequence[str], rows: Sequence[dict[str, Any]],
             *, view: str = "", **kwargs):
        columns = list(columns)
        rows = list(rows)
        # 「视角」列只加在**随视角变化**的表上。视角无关的表也加一列，只会把宽度
        # 浪费在三份一模一样的值上；而 ``VIEW_SHEETS`` 那几张不加就分不清是哪一块。
        if view and title in VIEW_SHEETS:
            columns = ["视角"] + columns
            rows = [{"视角": view, **row} for row in rows]
        cols, with_query = _with_query(columns, rows, queries)
        cols, with_query = _with_source_testset(
            cols, with_query, sources, enabled=multi_testset)
        cols, with_query = _with_seq(cols, with_query, seqs)
        if title in workbook.sheetnames:
            # 同一张表的下一个视角块：表头已经建好，只往下追加行。
            # **不能**再调 ``_sheet``——openpyxl 的 ``create_sheet`` 遇到重名会静默
            # 改成 ``xxx1`` / ``xxx2``，那就变成三张分开的表，「视角」列也白加了。
            worksheet = workbook[title]
            stored = [cell.value for cell in worksheet[1]]
            for row in with_query:
                worksheet.append([_fmt(row.get(column)) for column in stored])
            worksheet.auto_filter.ref = worksheet.dimensions
            return worksheet
        return _sheet(workbook, title, cols, with_query, **kwargs)

    return emit


def _emit_sheets(results: EvalResults, out_dir: Path, emit, *,
                 views: Sequence[tuple[str, str]]) -> None:
    """把整套 sheet 写进 ``emit``。

    ``views`` 是 ``(视角标签, perspective)`` 序列，决定"一行属于哪个视角"：

    * ``[("", perspective)]`` —— 每个视角一份工作簿（``write_workbooks``）：
      ``VIEW_SHEETS`` 各发一块、不带「视角」列，版式与历史产物逐字一致；
    * ``list(VIEW_GRID)`` —— 单份工作簿（``write_workbook``）：``VIEW_SHEETS``
      按 P0/P1/P2 各发一块并加「视角」列，其余表只发一次。

    ``P0`` 与 ``P1`` 用同一套全维网格，所以两种模式下它们都读 ``perspective`` 为
    ``P1`` 的那一份材料——差异只在"取自身全部可评维度"还是"取各平台交集"，而当
    一道题上各平台的适用维度集合相同（本批如此）时两者逐位相等。
    """
    cache: dict[str, tuple] = {}

    def material(perspective: str):
        """逐题分／逐维明细／分歧台账／HardGate 裁决四张表的行，按视角缓存。"""
        if perspective in cache:
            return cache[perspective]
        per_question, dimension_rows, disputes, hardgates = [], [], [], []
        for record in results.records:
            score = record.score_for(perspective)
            if score is None:
                continue
            per_question.append(_score_row(record, perspective, score, results))
            dimension_rows.extend(_dimension_rows(record, perspective, score, results))
            disputes.extend(_dispute_rows(
                record, results.evidence,
                dimensions={
                    d.dimension for d in score.dimensions
                    if d.score_status not in {"excluded_by_policy", "not_applicable"}
                },
                manual_by_dimension={
                    d.dimension: d.manual_adjustment
                    for d in score.dimensions
                    if d.manual_adjustment
                },
            ))
            hardgates.extend(_hardgate_rows(record, score, results.evidence))
        cache[perspective] = (per_question, dimension_rows, disputes, hardgates)
        return cache[perspective]

    def E(title: str, columns: Sequence[str], rows, **kwargs):
        """视角无关的表：整份工作簿里只发一次。"""
        return emit(title, columns, rows, **kwargs)

    def S(title: str, columns: Sequence[str], build, **kwargs):
        """随视角变化的表：``views`` 里每个视角发一块。"""
        for label, perspective in views:
            emit(title, columns, build(perspective), view=label, **kwargs)

    # 剔除视图要在摘要第一张表上留一行：下面的排名与逐题表是「剩下的题」的分母，
    # 而「方法与限制」页里的 Gold 覆盖、运行分母记的是整批。不写明，读者按两套
    # 分母对账，差额会被当成报表算错。
    def _with_exclusion_note(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        note = (results.diagnostics or {}).get("本版剔除") or {}
        if not note:
            return list(rows)
        tasks = list(note.get("任务") or [])
        return list(rows) + [{
            "项目": "本版剔除的题",
            "值": (f"剔除 {len(tasks)} 道题（{'、'.join(tasks)}）；"
                   f"本版排名与逐题结论覆盖 {note.get('本版任务数')} 道题，"
                   f"批次本身仍是 {note.get('批次任务数')} 题"),
        }]

    def _summary_of(perspective: str) -> list[dict[str, Any]]:
        return results.perspectives.get(perspective, [])

    S("01_发布摘要", COLS_SUMMARY,
      lambda p: _with_exclusion_note(_summary_rows(results, p, _summary_of(p))),
      widths={"项目": 26, "值": 90})

    S("02_平台排名", COLS_RANKING,
      lambda p: _ranking_rows(_summary_of(p), results))

    S("03_逐题正式分", COLS_PER_QUESTION, lambda p: material(p)[0])
    S("04_双Judger逐维度明细", COLS_DIMENSION, lambda p: material(p)[1])
    E("05_证据登记", COLS_EVIDENCE, [e.to_row() for e in results.evidence])
    S("06_分歧与人工裁决", COLS_DISPUTE, lambda p: material(p)[2],
      widths={"是否超限（分差≥2）": 18, "人工决定": 14, "确认级别": 12,
              "处理效果": 26, "审核人": 12, "审核备注": 40})
    S("07_HardGate裁决", COLS_HARDGATE, lambda p: material(p)[3],
      widths={"人工决定": 14, "确认级别": 12, "处理效果": 26,
              "审核人": 12, "审核备注": 40})

    # Layer 1C 一致性复核的人审入口（方案 §11，用户第 6 项）：把"相对比较说 A 赢、
    # 但绝对分 A 明显低"这类冲突逐条摆出来，最后四列留给人工填结论与修订记录。
    # 视角无关（相对比较只比 Layer 1 结果维度），所以整份工作簿只带一份。
    # 位置紧随 HardGate 之后（用户第 5 项）：它读的正是 06/07 两页的人工结论，
    # 排在它们后面才读得顺；原先落在 25 号，等于让人翻到最后才找得到复核入口。
    E("08_相对比较一致性复核", COLS_CONSISTENCY_REVIEW,
      _consistency_review_rows(results),
      widths={"触发依据": 70, "判分理由": 50, "绝对维度分（各平台）": 30,
              "建议处理动作": 30, "修订理由（待填）": 40,
              "受影响范围（待填）": 30, "局部重算记录（待填）": 40})
    S("09_版本与审计", COLS_AUDIT, lambda p: _audit_rows(results, p),
      widths={"项目": 30, "值": 90})

    E("10_思考与计划轨迹", COLS_PROCESS, _process_rows(results),
      widths={"内容": 90})

    E("11_子Agent明细", COLS_SUBAGENT, _subagent_rows(results),
      widths={"工具名": 40, "Skill": 26, "思考轨迹": 60})

    E("12_子Agent工具调用明细", COLS_SUBAGENT_TOOL,
      _subagent_tool_rows(results),
      widths={"工具名": 30, "工具入参": 60, "工具返回": 60, "错误": 30})

    E("13_调用结果计数", COLS_OUTCOMES, _outcome_rows(results),
      widths={"成功率": 10, "子Agent明细是否采集": 22})

    # Layer 1B 相对比较（方案 §10）：三个 Agent 一次对比的逐题结论与平台级计数。
    # 它是视角无关的（只比 Layer 1 结果维度、不读绝对分）。
    E("14_相对比较", COLS_LISTWISE, _listwise_rows(results),
      widths={"相对结论": 30, "候选集合版本": 44})
    E("15_listwise计分板", COLS_LISTWISE_BOARD, _listwise_board_rows(results),
      widths={"与其他平台胜场": 40})

    # Layer 2 的 §12.1 过程合同与 Trace 采集覆盖：回答「功能路径/失败恢复为什么
    # 不出分」。它同样是视角无关的（与分无关）。
    E("16_过程合同", COLS_CONTRACT, _contract_rows(results),
      widths={"合同项": 30, "中文名": 22, "§12.1 要求": 60,
              "需补采集字段": 46, "说明": 60})
    E("17_Trace采集覆盖", COLS_FIELD_AUDIT, _field_audit_rows(results),
      widths={"采集字段": 28, "缺它挡住": 26, "用途": 34})

    # Layer 2 过程质量（方案 §12）与 Layer 3 评测有效性（方案 §8／§14／§16）：
    # 这两层此前只在「16_过程合同」里露一个就绪度摘要，逐维过程分与准入/可信性
    # 结论算出来了却没地方看（用户第 5 项）。19-23 是**视角无关**的（不读绝对分、
    # 不因视角改判）；18 读的是视角自己的维度分，所以随视角变化。
    S("18_Layer2过程质量", COLS_LAYER2, lambda p: _layer2_rows(results, p),
      widths={"维度中文": 20, "子项": 24, "子项状态": 24, "子项分": 22,
              "过程公式与代入": 56, "合成公式": 44, "加权贡献(百分制)": 18,
              "说明": 52,
              "最终分来源": 26, "定分依据": 46, "是否计入正式分": 26,
              "过程合同就绪": 16, "总评状态": 20, "总评分说明": 52,
              "说明": 70})
    E("19_Layer3A准入检查", COLS_LAYER3A, _layer3a_rows(results),
      widths={"规则名": 26, "观测值": 60, "修复动作": 40, "证据引用": 28,
              "原因码": 24})
    E("20_Layer3A逐维就绪", COLS_LAYER3A_MATRIX, _layer3a_matrix_rows(results))
    E("21_Layer3B检查族", COLS_LAYER3B_FAMILY, _layer3b_family_rows(results),
      widths={"族名": 20, "受影响维度": 48, "失败影响": 40, "说明": 60})
    E("22_Layer3B逐项检查", COLS_LAYER3B_CHECK, _layer3b_check_rows(results),
      widths={"观测": 55, "说明": 60, "修复动作": 40})
    E("23_Layer3发布门禁", COLS_LAYER3_RELEASE, _layer3_release_rows(results),
      widths={"项目": 34, "值": 90})

    # 首次失败与重试明细：跑批里"第一次就失败、第 N 次才成功"是序列事实，
    # 既进评分（过程扣分）也进报告，缺了这张表就只剩一个扣分数字可看。
    S("24_失败与重试明细", COLS_FAILURE, lambda p: _failure_rows(results, p),
      widths={"首次失败·错误": 46, "扣分说明": 60, "明细": 60, "未恢复工具": 24})

    # §17 要求 21 类产出，但工程名与文档名不同。这张表把两者对上，
    # 「未生成」直接把缺失的交付物点名，不用读者逐个目录找。
    E("25_产出文件索引", COLS_DELIVERABLE, DELIV.index_rows(results, out_dir),
      widths={"§17 文件": 30, "实际产物": 78, "用途": 52, "必需性": 10, "状态": 24})

    # 成本总账与单价表（用户第 4/7 项）：跑批（父/子）+ 评委 + 动态 Gold 的
    # 每一笔金额，连同「按哪条价目算的」「另一个函数算出来是多少」一起落盘。
    # 视角无关（成本不因视角改判），所以整份工作簿只带一份。数字与 HTML 的
    # 「成本总账」页同源（``usage_cost``）。
    E("26_成本总账", COLS_COST, _cost_rows(results),
      widths={"口径": 16, "对象": 34, "模型": 26, "单价依据": 22,
              "原生输入Token": 16, "原生缓存读Token": 18, "原生输出Token": 16,
              "原生总Token": 16, "原生子AgentToken": 18,
              "计费Fresh输入": 16, "计费缓存命中": 16, "计费输出": 14,
              "计费可计费Token": 18, "说明": 70})
    E("27_单价表", COLS_PRICE, _price_rows(results),
      widths={"模型/键": 30, "说明": 56})


def _report_prefix(results: EvalResults, prefix: str) -> str:
    return (prefix or results.batch_id or "batch").strip("-") or "batch"


def write_workbooks(results: EvalResults, out_dir: Path, *, prefix: str = "") -> list[Path]:
    """Write one workbook per perspective.  Returns the paths written.

    ``prefix`` 是题集标签。**默认不再写死 ``SMOKE12``**——那会让换一个测试集跑出来的
    报告仍叫 ``SMOKE12-…``。正常入口是 ``pipeline.write_reports``，它按
    ``config.TEST_SET_XLSX`` 的文件名算出标签再传进来；直接调用本函数又不传时，退回
    ``results.batch_id``，宁可拿批次号也不假装知道是哪个题集。

    **正常跑批不再走这里**（见 :func:`write_workbook`）；保留它是给
    ``manual-report --workbooks`` —— 人工复核时按视角拆开看仍然方便。
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    prefix = _report_prefix(results, prefix)
    if not results.evidence:
        results.evidence = build_evidence(results.records)

    queries, sources, multi_testset, seqs = _report_emit_context(results)
    written: list[Path] = []
    for perspective in PERSPECTIVES:
        workbook = Workbook()
        workbook.remove(workbook.active)
        _emit_sheets(results, out_dir,
                     _make_emit(workbook, queries, sources, multi_testset, seqs),
                     views=[("", perspective)])
        # 文件名统一从 naming 取（前缀 Agent_Harness_Eval…），别在这里再拼一次。
        path = out_dir / NAMING.detail_name(
            prefix, results.batch_id or "batch", perspective)
        workbook.save(path)
        written.append(path)
    _warn_stale_reports(out_dir, written)
    return written


def write_workbook(results: EvalResults, out_dir: Path, *, prefix: str = "") -> Path:
    """写**单份**工作簿——正常跑批的 Excel 产物。

    以前按视角拆成「（审阅一结果明细）」「（审阅二结果明细）」两份：人工看完要自己
    把两份对起来，HTML 又是第三份文件，三边各说各话时很难定位。现在一份文件、
    ``VIEW_SHEETS`` 那几张表里按「视角」列堆 ``P0`` / ``P1`` / ``P2``，其余表只发
    一次；HTML 的主报告与三视角页签读的是**同一份** ``results``，两边不会再漂。
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    prefix = _report_prefix(results, prefix)
    if not results.evidence:
        results.evidence = build_evidence(results.records)

    queries, sources, multi_testset, seqs = _report_emit_context(results)
    workbook = Workbook()
    workbook.remove(workbook.active)
    _emit_sheets(results, out_dir,
                 _make_emit(workbook, queries, sources, multi_testset, seqs),
                 views=list(VIEW_GRID))
    path = out_dir / NAMING.results_name(prefix, results.batch_id or "batch")
    workbook.save(path)
    _warn_stale_reports(out_dir, [path])
    return path


def _warn_stale_reports(out_dir: Path, written: list[Path]) -> None:
    """点名同一 ``06_reports/`` 里**上一代**的报告，别让人读错。

    报告文件名带 ``batch_id``，而 ``batch_id`` 在两个入口曾取过两个值（跑批进程
    ``SMOKE12-<stamp>`` vs ``--run-dir`` 的 ``<stamp>``，见 ``pipeline.make_layout``
    的说明），于是补跑后那份**不会覆盖**补跑前那份，两代并存。更糟的是按文件名排序
    陈旧那份反而在后面（``…-SMOKE12-…`` > ``…-2026…``），``sorted(glob())[-1]``
    会静悄悄取到旧数字——实测就被它骗过一次，把 12:22 补跑前的失败率当成 13:06 的。

    这里**不删**：作废交付物该由人决定，不由报告生成器顺手做。只打印。
    """
    current = {p.name for p in written}
    # 上一代产物有两种名字：按视角拆分的「…结果明细」与更早的「…评测结果」单份。
    # 两种都要点名，否则换了命名规则后旧文件既不匹配又不会覆盖，静静躺在同目录。
    stale = sorted(
        (p for pattern in (
            "*_detail.xlsx",
            "*_evaluation_results.xlsx",
            "*结果明细*.xlsx",
            "*评测结果*.xlsx",
        )
         for p in out_dir.glob(pattern)
         if p.is_file() and p.name not in current),
        key=lambda p: p.stat().st_mtime,
    )
    if not stale:
        return
    print(f"⚠ {out_dir.name} 里另有 {len(stale)} 份旧一代报告，本次有效文件："
          f"{'、'.join(sorted(current))}", flush=True)
    for path in stale:
        stamp = datetime.fromtimestamp(path.stat().st_mtime).strftime("%m-%d %H:%M")
        print(f"    旧：{stamp}  {path.name}", flush=True)
