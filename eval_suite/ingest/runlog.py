"""Normalise a batch trace workbook into the engine's ``harness-runlog/2.2.1`` shape.

The three batch runners emit the same workbook contract (``汇总`` /
``工具调用明细`` / ``诊断``).  This module is the adapter that turns that
contract into the runlog the frozen validator engine consumes, so the
evaluation layer never has to know which harness produced the trace.

Everything here is derived from recorded telemetry.  Nothing is inferred from
the answer text except the tool names, which are also recorded.
"""
from __future__ import annotations

import json
import re
import importlib
import fnmatch
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from openpyxl import load_workbook

from eval_suite.core import config
from eval_suite.ingest.testset import Question

#: ``numbered()`` in the runners joins multi-valued cells as ``【1】a\n【2】b``.
_NUMBERED = re.compile(r"^【\d+】")

#: 轨迹工作簿的「最终输出」列会在正文末尾追加一段 ``【产物文件】`` 清单。它是
#: runner 写给 Excel 读者的**索引**，不是模型的答复：正文为空时这一段照样有
#: 近千字，于是「最终输出才 982 字」被读成"有实质作答"，而交付件清单进 J1/J2
#: 的评分包时又会被当成正文的一部分。
#: 也要认**整格都是清单**的那种：正文为空时 runner 写出来就是
#: ``"\n\n【产物文件】\n- ..."``，读回来常常已经不带前导换行（``^\s*`` 那一支）。
#: 20261106-220903 q01 OpenClaw-Codex 就是这一种，982 字的单元格一个字正文都没有。
_ARTIFACT_BLOCK = re.compile(r"(?:^|\n)\s*【产物文件】\s*\n.*\Z", re.S)


def strip_artifact_block(text: str) -> str:
    """去掉轨迹工作簿追加的产物清单，只留答复正文。

    只认**末尾**那一段（``\n【产物文件】\n`` 一直到结尾）：正文中间提到这四个字
    不该被截掉。判「这一格有没有实质作答」与喂给评委的答复都用这一份。
    """
    return _ARTIFACT_BLOCK.sub("", str(text or "")).strip()


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _number(value: Any) -> float | None:
    text = _text(value).replace(",", "")
    if not text:
        return None
    match = re.search(r"[-+]?\d+(?:\.\d+)?", text)
    return float(match.group()) if match else None


def _split_numbered(value: Any) -> list[str]:
    """Inverse of the runners' ``numbered()`` helper."""
    text = _text(value)
    if not text:
        return []
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not any(_NUMBERED.match(line) for line in lines):
        return [text]
    return [_NUMBERED.sub("", line).strip() for line in lines]


def _normalise_question(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


# --------------------------------------------------------------------------
# Trace workbook
# --------------------------------------------------------------------------

@dataclass
class ToolCall:
    seq: int
    name: str
    args: str = ""
    result: str = ""
    error: str = ""
    status: str = ""


@dataclass
class ProcessBlock:
    """One row of the trace workbook's ``思考与计划`` sheet.

    ``kind`` is one of ``思考`` / ``计划快照`` / ``审批``.  The sheet exists
    because the reasoning text is far too long to sit in ``汇总``.
    """

    seq: int
    kind: str
    step: str = ""
    text: str = ""
    status: str = ""


#: ``类型`` values the runners write into ``思考与计划``, mirrored from
#: ``config.PROCESS_KIND_*``.  Kept as a literal so a workbook written by an
#: older runner still parses.
KIND_REASONING = "思考"
KIND_PLAN = "计划快照"
KIND_APPROVAL = "审批"


def fresh_and_cached(prompt: float | None,
                     cached_read: float | None) -> tuple[float, float]:
    """Split a prompt-token count into ``(fresh, cached)``.

    The ``prompt - cached_read`` split is only correct when the harness reports
    **gross** prompt tokens — one that already contains ``cached_input_tokens``
    (Codex: ``total_tokens = input + output``, so ``input`` includes the hits).
    Some harnesses report **net** input and list the cache reads alongside it,
    so there ``cached_read`` can exceed ``prompt`` (for example input 124,646 vs
    cacheRead 1,139,456) and subtracting would zero out real spend.

    Rule: subtract only when the cache read fits inside the prompt.  Where it
    does not, the harness is reporting a net figure and the prompt is taken at
    face value as fresh.

    Shared with ``metrics.estimate_cost`` so the billable total and the price
    can never disagree about what "fresh" means.
    """
    prompt = prompt or 0.0
    cached = cached_read or 0.0
    if cached <= prompt:
        return max(prompt - cached, 0.0), cached
    return prompt, cached


def _billable(prompt: float | None, cached_read: float | None,
              output: float | None, total: float | None) -> float | None:
    """Uncached input plus output — the ``efficiency_metric_basis`` quantity."""
    if prompt is None and output is None:
        return total
    fresh, _cached = fresh_and_cached(prompt, cached_read)
    return fresh + (output or 0.0)


@dataclass
class SubagentInfo:
    """One spawned sub-agent session, from the ``子Agent明细`` sheet."""

    key: str = ""
    label: str = ""
    status: str = ""
    seconds: float | None = None
    input_tokens: float | None = None
    output_tokens: float | None = None
    cached_read_tokens: float | None = None
    total_tokens: float | None = None
    tool_call_count: float | None = None
    tool_names_raw: str = ""
    skills_raw: str = ""
    #: 子会话的思考链路（2026-10-12 加）。与父会话的 ``TraceRow.reasoning_*`` 同口径：
    #: ``reasoning_text`` 是全文（来自 ``思考轨迹`` 列），另两列是摘要计数。
    #: 老批次的工作簿没有这三列，读出来是空/0——那是「未采集」，不是「没思考」。
    reasoning_block_count: float | None = None
    reasoning_chars: float | None = None
    reasoning_text: str = ""
    #: 该子会话的逐次工具调用，来自 ``子Agent工具调用明细``。粒度与父会话的
    #: ``TraceRow.tool_calls`` 相同。明细表缺失时为空列表——调用方按「未采集」
    #: 处理，不得把它当成「这个子 Agent 没调工具」。
    tool_calls: list[ToolCall] = field(default_factory=list)

    @property
    def skills(self) -> list[str]:
        return _split_numbered(self.skills_raw)

    @property
    def tool_names(self) -> list[str]:
        return _split_numbered(self.tool_names_raw)

    @property
    def billable_tokens(self) -> float | None:
        return _billable(self.input_tokens, self.cached_read_tokens,
                         self.output_tokens, self.total_tokens)


@dataclass
class TraceRow:
    """One ``汇总`` row, plus the tool calls joined from ``工具调用明细``."""

    index: int
    question: str
    started_at: str = ""
    ended_at: str = ""
    latency_seconds: float | None = None
    input_tokens: float | None = None
    output_tokens: float | None = None
    cached_read_tokens: float | None = None
    cached_write_tokens: float | None = None
    reasoning_tokens: float | None = None
    total_tokens: float | None = None
    tool_call_count: float | None = None
    tool_names_raw: str = ""
    final_output: str = ""
    artifact_paths_raw: str = ""
    status: str = ""
    error_raw: str = ""
    thread_id: str = ""
    rounds: float | None = None
    events_file: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    #: 过程轨迹。摘要列来自 ``汇总``，全文来自 ``思考与计划``。
    invoked_skills_raw: str = ""
    mentioned_skills_raw: str = ""
    subagent_input_raw: str = ""
    subagent_output_raw: str = ""
    reasoning_block_count: float | None = None
    reasoning_chars: float | None = None
    plan_source: str = ""
    plan_item_count: float | None = None
    plan_snapshots: float | None = None
    plan_summary_raw: str = ""
    approvals_raw: str = ""
    subagent_count: float | None = None
    subagent_tokens: float | None = None
    subagent_tool_calls: float | None = None
    subagent_skills_raw: str = ""
    subagent_seconds: float | None = None
    #: 本次实跑模型——**观测值**，各 runner 从平台自报的信源取证（见
    #: ``Harness对比评测-评测过程说明.md`` 的「模型溯源」一节）。空串表示取不到，
    #: 下游如实显示「未标注」，**不回退到配置声明值**。
    model: str = ""
    subagents: list[SubagentInfo] = field(default_factory=list)
    process_blocks: list[ProcessBlock] = field(default_factory=list)

    @property
    def tool_names(self) -> list[str]:
        return [c.name for c in self.tool_calls] or _split_numbered(self.tool_names_raw)

    @property
    def artifacts(self) -> list[str]:
        return _split_numbered(self.artifact_paths_raw)

    @property
    def errors(self) -> list[str]:
        return _split_numbered(self.error_raw)

    @property
    def billable_tokens(self) -> float | None:
        """The **parent session's** uncached input plus output.

        Falls back to total input when the harness reports no cache split, and
        to ``总Token`` when nothing else is available.  See ``_billable`` for
        why the cache subtraction is conditional.

        This is the parent-only figure.  The efficiency basis the report and
        the judge use is ``billable_tokens_total`` (parent + sub-agents); this
        one is kept for auditing the split.
        """
        return _billable(self.input_tokens, self.cached_read_tokens,
                         self.output_tokens, self.total_tokens)

    @property
    def subagent_billable_tokens(self) -> float | None:
        """Sub-agents' uncached input plus output, summed over the sessions.

        ``None`` when nothing was spawned — distinct from ``0.0``, so a report
        can tell "no sub-agents" from "sub-agents that somehow used nothing".
        """
        if not self.subagents:
            return None
        total = 0.0
        for item in self.subagents:
            total += item.billable_tokens or 0.0
        return total

    @property
    def billable_tokens_total(self) -> float | None:
        """What finishing this question actually cost: parent + sub-agents.

        Platforms that fan out to parallel sub-agents would otherwise look
        cheaper than they are, because the parent trace alone misses everything
        spent in the children.  This is the basis ``metrics.billable_tokens``
        and the efficiency budget use; the parent/sub split stays in the runlog
        so the difference is auditable.
        """
        parent = self.billable_tokens
        sub = self.subagent_billable_tokens
        if parent is None:
            return sub
        return parent + (sub or 0.0)

    @property
    def retries(self) -> float:
        """Actual retry attempts.

        The runners record clarification rounds rather than transport retries;
        with a single-round question that is 0.  Errors that were followed by a
        further round count as one retry each, capped at the round count.
        """
        rounds = int(self.rounds or 1)
        return float(max(rounds - 1, 0))


@dataclass
class TraceWorkbook:
    harness: str
    path: Path
    rows: list[TraceRow]
    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    #: ``汇总`` 表头与 ``config.TRACE_SUMMARY_COLUMNS`` 的差异。非空说明工作簿是
    #: 旧版 runner 写的或 runner 漂了——缺的列会被静默读成空，所以必须报出来。
    contract_warnings: list[str] = field(default_factory=list)


def _header_map(header: Iterable[Any]) -> dict[str, int]:
    return {_text(name): idx for idx, name in enumerate(header) if _text(name)}


def read_trace_workbook(path: Path, harness: str) -> TraceWorkbook:
    path = Path(path)
    workbook = load_workbook(path, read_only=True, data_only=True)

    if "汇总" not in workbook.sheetnames:
        raise ValueError(f"{path.name}: no 汇总 sheet (found {workbook.sheetnames})")

    summary_rows = list(workbook["汇总"].iter_rows(values_only=True))
    if not summary_rows:
        return TraceWorkbook(harness=harness, path=path, rows=[])
    columns = _header_map(summary_rows[0])

    missing = [c for c in ("序号", "问题", "最终输出") if c not in columns]
    if missing:
        raise ValueError(f"{path.name}: 汇总 missing columns {missing}")

    # 列契约核对。**只警告不抛**：旧批次的冻结工作簿仍要被重新评分，列少几项
    # 不该让整批读不进来；但静默留空又会把「没这列」伪装成「值是空」，所以要吵。
    contract_warnings: list[str] = []
    absent = [c for c in config.TRACE_SUMMARY_COLUMNS if c not in columns]
    if absent:
        contract_warnings.append(
            f"{path.name}: 汇总缺 {len(absent)} 列 {absent}"
            f"（比契约 {len(config.TRACE_SUMMARY_COLUMNS)} 列少）——这些列会被读成空值")
    expected = [c for c in config.TRACE_SUMMARY_COLUMNS if c in columns]
    actual = [c for c in _header_map(summary_rows[0]) if c in config.TRACE_SUMMARY_COLUMNS]
    if expected != actual:
        contract_warnings.append(
            f"{path.name}: 汇总列序与契约不一致，解析按表头名走，不受影响，但报告列可能错位")
    for warning in contract_warnings:
        print(f"! {warning}")

    def cell(row: tuple[Any, ...], name: str) -> Any:
        idx = columns.get(name)
        return row[idx] if idx is not None and idx < len(row) else None

    rows: list[TraceRow] = []
    by_index: dict[int, TraceRow] = {}
    for raw in summary_rows[1:]:
        index_value = _number(cell(raw, "序号"))
        if index_value is None:
            continue
        index = int(index_value)
        row = TraceRow(
            index=index,
            question=_text(cell(raw, "问题")),
            started_at=_text(cell(raw, "开始时间")),
            ended_at=_text(cell(raw, "结束时间")),
            latency_seconds=_number(cell(raw, "总耗时(秒)")),
            input_tokens=_number(cell(raw, "输入Token")),
            output_tokens=_number(cell(raw, "输出Token")),
            cached_read_tokens=_number(cell(raw, "缓存Token(读)")),
            cached_write_tokens=_number(cell(raw, "缓存Token(写)")),
            reasoning_tokens=_number(cell(raw, "推理Token")),
            total_tokens=_number(cell(raw, "总Token")),
            tool_call_count=_number(cell(raw, "工具调用数")),
            tool_names_raw=_text(cell(raw, "调用工具名")),
            final_output=_text(cell(raw, "最终输出")),
            artifact_paths_raw=_text(cell(raw, "产物文件路径")),
            status=_text(cell(raw, "状态")),
            error_raw=_text(cell(raw, "错误信息")),
            thread_id=_text(cell(raw, "Thread ID")),
            rounds=_number(cell(raw, "轮次")),
            events_file=_text(cell(raw, "原始事件文件")),
            # 这四列 runner 一直在写，归一化时却被整段跳过——补上。
            invoked_skills_raw=_text(cell(raw, "调用Skill名")),
            mentioned_skills_raw=_text(cell(raw, "提及Skill名")),
            subagent_input_raw=_text(cell(raw, "子Agent输入")),
            subagent_output_raw=_text(cell(raw, "子Agent输出")),
            reasoning_block_count=_number(cell(raw, "思考块数")),
            reasoning_chars=_number(cell(raw, "思考字符数")),
            plan_source=_text(cell(raw, "Plan来源")),
            plan_item_count=_number(cell(raw, "Plan项数")),
            plan_snapshots=_number(cell(raw, "Plan快照数")),
            plan_summary_raw=_text(cell(raw, "Plan摘要")),
            approvals_raw=_text(cell(raw, "审批")),
            subagent_count=_number(cell(raw, "子Agent数")),
            subagent_tokens=_number(cell(raw, "子AgentToken")),
            subagent_tool_calls=_number(cell(raw, "子Agent工具调用数")),
            subagent_skills_raw=_text(cell(raw, "子AgentSkill")),
            subagent_seconds=_number(cell(raw, "子Agent耗时(秒)")),
            model=_text(cell(raw, "模型")),
        )
        rows.append(row)
        by_index[index] = row

    # Structured tool calls, when the runner emitted the detail sheet.
    if "工具调用明细" in workbook.sheetnames:
        detail_rows = list(workbook["工具调用明细"].iter_rows(values_only=True))
        if detail_rows:
            detail_cols = _header_map(detail_rows[0])

            def dcell(row: tuple[Any, ...], name: str) -> Any:
                idx = detail_cols.get(name)
                return row[idx] if idx is not None and idx < len(row) else None

            for raw in detail_rows[1:]:
                owner = _number(dcell(raw, "问题序号"))
                if owner is None:
                    continue
                parent = by_index.get(int(owner))
                if parent is None:
                    continue
                parent.tool_calls.append(
                    ToolCall(
                        seq=int(_number(dcell(raw, "调用序")) or len(parent.tool_calls) + 1),
                        name=_text(dcell(raw, "工具名")),
                        args=_text(dcell(raw, "工具入参")),
                        result=_text(dcell(raw, "工具返回")),
                        error=_text(dcell(raw, "错误")),
                        status=_text(dcell(raw, "状态")),
                    )
                )

    # 过程轨迹明细：思考全文 / 计划快照 / 审批。汇总表只有计数，全文在这张表。
    if "思考与计划" in workbook.sheetnames:
        process_rows = list(workbook["思考与计划"].iter_rows(values_only=True))
        if process_rows:
            process_cols = _header_map(process_rows[0])

            def pcell(row: tuple[Any, ...], name: str) -> Any:
                idx = process_cols.get(name)
                return row[idx] if idx is not None and idx < len(row) else None

            for raw in process_rows[1:]:
                owner = _number(pcell(raw, "问题序号"))
                if owner is None:
                    continue
                parent = by_index.get(int(owner))
                if parent is None:
                    continue
                parent.process_blocks.append(
                    ProcessBlock(
                        seq=int(_number(pcell(raw, "序")) or len(parent.process_blocks) + 1),
                        kind=_text(pcell(raw, "类型")),
                        step=_text(pcell(raw, "步骤")),
                        text=_text(pcell(raw, "内容")),
                        status=_text(pcell(raw, "状态")),
                    )
                )

    # 子 Agent 明细：每个子会话一行。三个平台的工作簿都有这张表（可能是空的），
    # 所以这里不需要按平台分支。
    if config.TRACE_SUBAGENT_SHEET in workbook.sheetnames:
        sub_rows = list(workbook[config.TRACE_SUBAGENT_SHEET].iter_rows(values_only=True))
        if sub_rows:
            sub_cols = _header_map(sub_rows[0])

            def scell(row: tuple[Any, ...], name: str) -> Any:
                idx = sub_cols.get(name)
                return row[idx] if idx is not None and idx < len(row) else None

            for raw in sub_rows[1:]:
                owner = _number(scell(raw, "问题序号"))
                if owner is None:
                    continue
                parent = by_index.get(int(owner))
                if parent is None:
                    continue
                parent.subagents.append(
                    SubagentInfo(
                        key=_text(scell(raw, "子AgentID")),
                        label=_text(scell(raw, "标签")),
                        status=_text(scell(raw, "状态")),
                        seconds=_number(scell(raw, "耗时(秒)")),
                        input_tokens=_number(scell(raw, "输入Token")),
                        output_tokens=_number(scell(raw, "输出Token")),
                        cached_read_tokens=_number(scell(raw, "缓存Token(读)")),
                        total_tokens=_number(scell(raw, "总Token")),
                        tool_call_count=_number(scell(raw, "工具调用数")),
                        tool_names_raw=_text(scell(raw, "工具名")),
                        skills_raw=_text(scell(raw, "Skill")),
                        reasoning_block_count=_number(scell(raw, "思考块数")),
                        reasoning_chars=_number(scell(raw, "思考字符数")),
                        reasoning_text=_text(scell(raw, "思考轨迹")),
                    )
                )

    # 子 Agent 的逐次工具调用：回挂到上面那张表建好的 SubagentInfo 上。
    # 归属靠 (问题序号, 子AgentID) 两级定位。ID 对不上就记一条契约警告并跳过——
    # 静默塞给该题的第一个子会话会让「谁调了什么」张冠李戴，而这正是这张表唯一的作用。
    if config.TRACE_SUBAGENT_TOOL_SHEET in workbook.sheetnames:
        st_rows = list(workbook[config.TRACE_SUBAGENT_TOOL_SHEET].iter_rows(values_only=True))
        if st_rows:
            st_cols = _header_map(st_rows[0])

            def tcell(row: tuple[Any, ...], name: str) -> Any:
                idx = st_cols.get(name)
                return row[idx] if idx is not None and idx < len(row) else None

            unmatched: dict[str, int] = {}
            for raw in st_rows[1:]:
                owner = _number(tcell(raw, "问题序号"))
                if owner is None:
                    continue
                parent = by_index.get(int(owner))
                if parent is None:
                    continue
                key = _text(tcell(raw, "子AgentID"))
                target = next((s for s in parent.subagents if s.key == key), None)
                if target is None:
                    unmatched[f"q{int(owner):02d}/{key[:16]}"] = 1
                    continue
                target.tool_calls.append(
                    ToolCall(
                        seq=int(_number(tcell(raw, "调用序")) or len(target.tool_calls) + 1),
                        name=_text(tcell(raw, "工具名")),
                        args=_text(tcell(raw, "工具入参")),
                        result=_text(tcell(raw, "工具返回")),
                        error=_text(tcell(raw, "错误")),
                        status=_text(tcell(raw, "状态")),
                    )
                )
            if unmatched:
                contract_warnings.append(
                    f"{config.TRACE_SUBAGENT_TOOL_SHEET} 有 {sum(unmatched.values())} 行找不到"
                    f"对应的子会话（{('、'.join(list(unmatched)[:5]))}）；这些调用已跳过，"
                    "未计入任何子 Agent")

    diagnostics: list[dict[str, Any]] = []
    if "诊断" in workbook.sheetnames:
        diag_rows = list(workbook["诊断"].iter_rows(values_only=True))
        if diag_rows:
            diag_cols = [n for n in (_text(c) for c in diag_rows[0]) if n]
            for raw in diag_rows[1:]:
                diagnostics.append({
                    diag_cols[i]: _text(raw[i]) if i < len(raw) else ""
                    for i in range(len(diag_cols))
                })

    return TraceWorkbook(harness=harness, path=path, rows=rows,
                         diagnostics=diagnostics, contract_warnings=contract_warnings)


def find_trace_workbooks(batch_dir: Path) -> dict[str, Path]:
    """Locate the newest trace workbook per harness under ``batch_dir``.

    Two naming conventions have to be recognised: the runners' own
    ``<agent>_trace_<stamp>.xlsx`` and the ``<Harness>-trace.xlsx`` this pipeline
    writes when it invokes them.  Matching only the former meant a batch that
    had just succeeded looked like a batch that had never run.

    ``Claude`` is included because it can be the batch's **Gold generator**, not
    because it is an evaluated platform by default: the dynamic Gold is derived
    from its workbook, so it has to be findable.  It is not in
    ``config.HARNESSES`` unless explicitly enabled, and ``pipeline._load_traces``
    iterates that list -- so finding its workbook here cannot turn it into a
    scored run on its own.
    """
    batch_dir = Path(batch_dir)
    found: dict[str, Path] = {}
    patterns = {
        "Codex": ("codex_trace_*.xlsx", "Codex-trace.xlsx"),
        "DSH": ("dsh_trace_*.xlsx", "DSH-trace.xlsx"),
        config.OPENCLAW_CODEX_HARNESS: ("openclaw_codex_trace_*.xlsx",
                                        "OpenClaw-Codex-trace.xlsx"),
        # Gold 生成者可以由 ``--gold-harness`` 换成 Codex/DSH 等，但它们各自
        # 已有自己的条目；这里只登记 Claude 的文件名，不能再用
        # ``config.GOLD_HARNESS`` 当键——那会覆盖同名平台自己的 glob。
        "Claude": ("claude_trace_*.xlsx", "Claude-trace.xlsx"),
        config.WORKBUDDY_HARNESS: ("workbuddy_trace_*.xlsx",
                                   "WorkBuddy-trace.xlsx"),
    }
    for harness, candidates in patterns.items():
        matches: list[Path] = []
        for pattern in candidates:
            matches.extend(batch_dir.rglob(pattern))
        if matches:
            found[harness] = max(matches, key=lambda p: p.stat().st_mtime)
    return found


# --------------------------------------------------------------------------
# Runlog construction
# --------------------------------------------------------------------------

def match_questions(
    rows: list[TraceRow], questions: list[Question]
) -> dict[int, Question]:
    """Map trace rows to questions by exact text, falling back to row order."""
    by_text: dict[str, Question] = {}
    for question in questions:
        by_text.setdefault(_normalise_question(question.query), question)

    mapping: dict[int, Question] = {}
    unmatched: list[TraceRow] = []
    for row in rows:
        question = by_text.get(_normalise_question(row.question))
        if question is None:
            unmatched.append(row)
        else:
            mapping[row.index] = question

    # The runners execute the question workbook in order, so positional
    # fallback is safe when a runner normalises whitespace differently.
    if unmatched:
        ordered = [q for q in questions]
        for row in unmatched:
            position = row.index - 1
            if 0 <= position < len(ordered):
                mapping.setdefault(row.index, ordered[position])
    return mapping


#: Session states the runners report that mean the run did not actually
#: produce an answer, mapped to the Chinese status the reports expect.
_META_FAILED_STATES = {"failed", "error", "aborted", "cancelled", "canceled", "killed"}
_META_PENDING_STATES = {"running", "pending", "queued", "generating", "in_progress"}


def read_run_meta(events_file: str | Path | None) -> dict[str, Any]:
    """Runner-reported metadata for one run, or ``{}`` when unavailable.

    Each runner drops a ``<stem>.meta.json`` beside the raw event stream.  Only
    Each runner drops a ``<stem>.meta.json`` beside the raw event stream.  Not
    every runner populates the session row fully; when it is empty the caller
    falls back to the configured control condition.

    ``session_status`` matters because the trace workbook's 状态 column cannot be
    trusted on its own: a runner may derive it from spawn/timeout/approval
    signals only, so a session the backend failed with HTTP 500 is still stamped
    完成.  Recording the session's own state here lets the runlog downgrade it
    instead of scoring an empty answer as a success.
    ``projections`` is DSH's own parsed view of the session (todos, sub-agent
    catalog, session stats, user questions).  It used to be dropped on the floor
    here even though the runner had already written it to disk.
    """
    if not events_file:
        return {}
    meta_path = Path(str(events_file)).with_suffix(".meta.json")
    if not meta_path.exists():
        return {}
    try:
        payload = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}

    row = payload.get("sessionRow")
    row = row if isinstance(row, dict) else {}
    model = str(row.get("model") or payload.get("model") or "").strip()

    status = str(row.get("status") or "").strip().lower()
    if not status and payload.get("spawnError"):
        status = "failed"

    error = row.get("error")
    if isinstance(error, dict):
        detail = str(error.get("message") or error.get("code") or "")
    else:
        detail = str(error or "")
    if not detail and payload.get("spawnError"):
        detail = str(payload["spawnError"])
    if payload.get("timedOut"):
        status = status or "timeout"
        detail = detail or "跑批脚本报告单题超时"

    projections = payload.get("projections")
    projections = projections if isinstance(projections, dict) else {}

    return {
        "model": model,
        "session_status": status,
        "error": detail.strip()[:400],
        # 部分 runner 会明确写这两个键：``sessionSettled`` 说「这一行我等到终态了吗」，
        # ``sessionAborted`` 说会话是不是被主动中断的。
        # 只有前者为 False 时，``running`` 才真说明「没跑完」；否则那只是
        # `sessions.list` 快照早了一拍。见 ``effective_status``。
        "session_settled": payload.get("sessionSettled"),
        "session_aborted": bool(payload.get("sessionAborted")
                                 or row.get("abortedLastRun")),
        "rounds": str(payload.get("rounds") or ""),
        "projections": {
            "todos": projections.get("todos") or [],
            "subagent_catalog": projections.get("subagentCatalog") or [],
            "user_questions": projections.get("userQuestions") or {},
            "session_stats": projections.get("sessionStats") or {},
            "context_pressure": projections.get("contextPressure") or {},
            "agent_preset": projections.get("agentPreset") or "",
        },
    }


#: 轨迹状态里出现这些就是「没跑完」。与 ``metrics._FAIL_TOKENS`` 同源，但
#: **不 import**：``metrics`` 反过来 import ``runlog``，模块级互引会成环。
_TRACE_FAIL_TOKENS = ("失败", "超时", "异常", "未完成", "无进展", "挂起",
                      "fail", "error", "timeout", "aborted", "cancel")
#: 轨迹状态里出现这些才算「轨迹自己说跑完了」。
_TRACE_OK_TOKENS = ("成功", "完成", "ok", "success", "done", "completed")


def _trace_looks_finished(trace_status: str) -> bool:
    """轨迹列自己是否声称跑完了。见 ``effective_status``。"""
    text = (trace_status or "").strip().lower()
    if not text or any(t in text for t in _TRACE_FAIL_TOKENS):
        return False
    return any(t in text for t in _TRACE_OK_TOKENS)


def effective_status(trace_status: str, meta: dict[str, Any]) -> str:
    """Reconcile the trace workbook's 状态 with the runner's session state.

    The workbook column is a *runner* verdict, computed from spawn/timeout/
    approval signals; it does not look at what the backend session actually
    returned.  A session the gateway failed with HTTP 500 therefore arrives
    stamped 完成 with an empty answer, and scoring it as a success would credit
    a harness for a run that produced nothing.  The session state is the
    stronger evidence, so it wins wherever it says the run did not finish.
    """
    session = (meta.get("session_status") or "").strip().lower()
    if session in _META_FAILED_STATES:
        return "失败"
    if session in _META_PENDING_STATES:
        # 「会话行说没跑完」有两种来源，证据强度差很多：
        #   - **快照早了一拍**：最后一条事件（``lifecycle end`` / ``chat final``）
        #     落下来之后，后端把 ``status`` 翻成 ``done`` 是异步的，抓早了就还是
        #     ``running``。没有 ``abortedLastRun``、也没有 ``error``，这不构成失败
        #     证据。历史批次里 **2130 / 1698 字的完整回答**就是这么被
        #     降级成「未完成」的（状态列写着完成、工具明细齐全、产物齐全）。
        #   - **真的没跑完**：会话被主动中断，或 runner 等过终态也没等到。
        # 只有第二种才覆盖轨迹的结论。判据落在部分 runner 写的 ``sessionSettled``
        # 上：老 meta（没这个键）与另两家 runner 保持原行为，不会因此被放宽。
        if (meta.get("session_settled") is False
                and not meta.get("session_aborted")
                and _trace_looks_finished(trace_status)):
            return trace_status
        return "未完成"
    return trace_status


# --------------------------------------------------------------------------
# 执行链：任务 / 运行 / 尝试 / 续跑
# --------------------------------------------------------------------------
# 一格（平台 × 题）在磁盘上可能留下**不止一份**事件流：
#
#   ``qNN.jsonl``              本次采用的执行
#   ``qNN.attemptK.jsonl``     runner 在**同一次派发内**做瞬时故障重试的留档
#   ``qNN.batchK.jsonl``       整题重发（补采）前对上一份的留档，K 是第几次派发
#   ``qNN.resumeK.jsonl``      断点续跑前对上一份的留档
#
# 只取 ``qNN.jsonl``（旧口径）会丢掉两类事实：①这一格被重发过几次、每次为什么
# 结束；②重发没救回来时，**此前那次完整交付**就再也找不回来了——补采的空答复会
# 顶掉它，而"补采输出不能覆盖此前已完成的实质交付"正是这条要防的事。
# 本段把整条链还原出来，并给出「最终采用哪一次」的判定规则。

_ATTEMPT_NAME = re.compile(
    r"^q(?P<index>\d+)(?:\.(?P<kind>attempt|batch|resume)(?P<seq>\d+)(?:-\d+)?)?$")

#: 阶段名 → 中文。``initial`` 是首发，其余是"这一次为什么重新跑"。
_STAGE_CN = {
    "initial": "首发",
    "retry": "同次派发内瞬时重试",
    "batch": "整题重发（补采）",
    "resume": "断点续跑",
}
_STAGE_OF_KIND = {"attempt": "retry", "batch": "batch", "resume": "resume"}

#: 「派发级」阶段：一次真实派发（首发 / 整题重发）。``retry``（同一次派发内部的
#: 瞬时重试）与 ``resume``（断点续跑）属于**同一次派发内部**，不参与派发排序。
_DISPATCH_STAGES = ("initial", "batch")


def label_dispatch_stages(attempts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按**时间先后**给派发级尝试标阶段名（原地改 ``stage`` / ``stage_cn``）。

    不能按文件名认：``qNN.batchK.jsonl`` 是**第 K 轮重发之前**对上一份的留档
    （``pipeline._archive_cell_events`` 写在重发之前），它装的是**更早**那一轮；而
    ``qNN.jsonl`` 装的才是最后一次重发。按文件名认会把首发标成「整题重发（补采）」、
    把补采标成「首发」——20261106-220903 DSH q03 现场：``q03.batch1.*`` 是 186.6 秒
    那次首发（未完成·停在确认），``q03.jsonl`` 是 1987.9 秒那次补采（空转无进展），
    而报告里的「执行链」正好写反。

    ``attempts`` 必须已按发生时间排好（``discover_cell_attempts`` 用 mtime 排）。
    """
    ordinal = 0
    for item in attempts:
        if item.get("stage") not in _DISPATCH_STAGES:
            continue
        ordinal += 1
        stage = "initial" if ordinal == 1 else "batch"
        item["stage"] = stage
        item["stage_cn"] = _STAGE_CN[stage]
    return attempts


#: 归因证据词。**只在拿到证据时才归因**，拿不到就记 ``unknown``：
#: 「说不出为什么」和「判定为 Agent 自身失败」在审计上是相反的两件事，
#: 混淆它们会让一条本该重跑的记录被当成平台能力的结论。
_ENV_EVIDENCE = (
    "gateway", "网关", "502", "503", "504", "500", "connection", "econnreset",
    "network", "网络", "rate limit", "429", "spawn", "服务不可用", "unavailable",
    "connect", "超时", "timeout",
)
_USER_EVIDENCE = ("用户中断", "aborted by user", "用户取消", "user cancel",
                  "user interrupt", "manually stopped")


def _runner_module(harness: str) -> Any:
    """惰性导入该 harness 的 runner，复用它的最终答复解析口径。

    不在这里另写一套「最后一条 assistant 文本」的规则：runner 的
    ``classify_items`` 才是「这次运行的有效最终回复」的权威口径。
    """
    script = config.BATCH_RUNNERS.get(harness)
    if script is None:
        return None
    root = str(Path(script).parent)
    if root not in sys.path:
        sys.path.insert(0, root)
    return importlib.import_module(Path(script).stem)


def _read_json_lines(path: Path) -> list[dict[str, Any]]:
    """逐行读一份事件流；坏行跳过，不打断整批。"""
    out: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            chunk = line.strip()
            if not chunk:
                continue
            try:
                item = json.loads(chunk)
            except ValueError:
                continue
            if isinstance(item, dict):
                out.append(item)
    except OSError:
        return []
    return out


def _chat_final_assistant_text(events: list[dict[str, Any]]) -> str:
    """事件流兜底：取最后一条 ``chat`` **终态** assistant 正文。

    各 runner 对"最终答复"的入口不统一：有的暴露 ``read_jsonl``+``classify_items``，
    有的用 ``read_events_file``+``classify_events``，还有的权威 transcript 在外部
    会话记录里、事件流里只有 ``chat`` 事件。这一条**只用终态整条消息**，不拼增量——
    把逐字增量拼起来会造出一段从没完整出现过、也就无法核对的文本。
    """
    latest = ""
    for item in events:
        if str(item.get("event") or "") != "chat":
            continue
        payload = item.get("payload") or {}
        if str(payload.get("state") or "").strip().lower() != "final":
            continue
        message = payload.get("message") or {}
        if str(message.get("role") or "").strip().lower() != "assistant":
            continue
        content = message.get("content")
        chunk = ""
        if isinstance(content, list):
            chunk = "\n".join(str(block.get("text") or "")
                              for block in content
                              if isinstance(block, dict) and block.get("type") == "text")
        elif isinstance(content, str):
            chunk = content
        if chunk.strip():
            latest = chunk          # 有多条终态消息时，后一条才是终稿
    return latest.strip()


def attempt_reply(harness: str, events_path: Any) -> tuple[str, str]:
    """一次执行的 ``(最终回复, 取值来源)``。

    先按该 runner 自己的入口取；取不到再退回事件流的 chat 终态消息。来源随产物
    落盘，审计时能分清「runner 口径的答复」与「从事件流兜底捞出来的答复」。
    """
    path = Path(events_path) if events_path else None
    if path is None or not path.is_file():
        return "", "no-events"
    module = _runner_module(harness)
    if module is None:
        return "", "no-runner"
    text = ""
    source = ""
    try:
        if hasattr(module, "read_jsonl") and hasattr(module, "classify_items"):
            events, _bad = module.read_jsonl(str(path))
            text = str(module.classify_items(events).get("final_output") or "")
            source = f"runner:{harness}.classify_items"
        elif hasattr(module, "read_events_file") and hasattr(module, "classify_events"):
            events = module.read_events_file(str(path))
            text = str(module.classify_events(events, {}).get("final_output") or "")
            source = f"runner:{harness}.classify_events"
        elif hasattr(module, "classify_runtime"):
            # OpenClaw 底座把轨迹写在 sqlite 的 runtime 事件表里，runner 的入口是
            # OpenClaw 底座把轨迹写在 sqlite 的 runtime 事件表里，runner 的入口是
            # ``classify_runtime``——另外两套入口它一个都没有，于是 OpenClaw 的
            # 每一格都取不到答复、执行链里全是"读不出正文"。
            text = str(module.classify_runtime(events).get("final_output") or "")
            source = f"runner:{harness}.classify_runtime"
    except Exception:  # noqa: BLE001 - 事件流坏了就退回兜底，不打死整批
        text = ""
    if not text.strip():
        text = _chat_final_assistant_text(_read_json_lines(path))
        source = f"events:{harness}.chat_final" if text.strip() else (source or "none")
    unmojibake = getattr(module, "unmojibake", None)
    if callable(unmojibake):
        try:
            text = unmojibake(text)
        except Exception:  # noqa: BLE001
            pass
    return text.strip(), source


def final_reply_from_events(harness: str, events_path: Any) -> str:
    """从原始事件流取一次执行的**有效最终回复**（只要正文）。

    读不出来返回空串，由调用方如实记录「取不到」，不阻断评测。
    """
    return attempt_reply(harness, events_path)[0]


def classify_attempt(*, meta: dict[str, Any], status: str, stage: str,
                     reply: str) -> tuple[str, str]:
    """一次尝试的**结束归因**：``(outcome, evidence)``。

    ``outcome`` ∈ ``completed`` / ``normal_recollection`` / ``env_failure`` /
    ``user_interrupt`` / ``agent_failure`` / ``unknown``。``evidence`` 是一句
    可复核的依据，随产物落盘——人工能据此推翻自动归因。
    """
    session = str(meta.get("session_status") or "").strip().lower()
    error = str(meta.get("error") or "").strip()
    low = error.lower()
    if meta.get("session_aborted") or any(t in low for t in _USER_EVIDENCE):
        return "user_interrupt", (f"会话被主动中断（sessionAborted"
                                  f"／{error[:100] or '无错误文本'}）")
    hit = next((t for t in _ENV_EVIDENCE if t in low), "")
    if hit:
        return "env_failure", f"错误文本命中环境/服务证据「{hit}」：{error[:120]}"
    if meta.get("spawn_error"):
        return "env_failure", f"进程没起来：{error[:120] or 'spawnError'}"
    # 只有**拿到**轨迹状态时，才允许用「没跑完」推断失败：留档尝试读不到工作簿
    # 那一行，状态是空的；把空状态当成"未完成"会把每一次健康的补采都判成失败。
    has_status = bool(str(status or "").strip())
    if session in _META_FAILED_STATES or (has_status and not _trace_looks_finished(status)):
        why = f"（{session or status}）" if (session or status) else ""
        detail = f"：{error[:120]}" if error else "，无错误文本"
        return "agent_failure", f"会话以失败态结束{why}{detail}"
    if not reply.strip():
        return "unknown", "执行自称完成但没有任何回复正文，无法归因"
    if stage in ("batch", "resume"):
        return "normal_recollection", "重跑后产出完整回复（正常补采）"
    if stage == "retry":
        return "completed", "同次派发内瞬时重试后产出完整回复"
    return "completed", "首发即产出完整回复"


def _attempt_manifest(run_dir: Path, index: int, kind: str, seq: int) -> list[dict[str, Any]]:
    """历史派发的**附件清单**（只记名字与大小，不搬内容）。

    \"补采覆盖了此前的交付\"这件事要能被看见，就至少得留下上一轮的清单。
    内容不复制是刻意的：交付物可能几十兆，为审计复制一份代价过大，
    而清单 + 路径已足够回答「上一轮交了什么」。
    """
    if not kind or seq <= 0:
        return []
    path = run_dir / f"q{index:02d}.{kind}{seq}.artifacts.json"
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else []


#: 跑批平台**自己**写进工作目录的运行时脚手架，不是模型的交付件，而且
#: ``mcp_*.mjs`` / ``mcporter.json`` 里带明文令牌（``Authorization: Bearer ...``）
#: ——收进 ``02_artifacts`` 等于把凭据当交付件发出去。
#: ⚠️ 写端在 ``runners/openclaw_codex_trace_eval.py`` 的 ``collect_artifacts()``，
#: 改一处必须改两处。读端也要排一遍是因为**历史批次**：附件清单
#: ``qNN.batchN.artifacts.json`` 与工作簿的「产物文件路径」都是跑批那一版 runner
#: 写的，runner 升级不会回头改它们，于是老批次重算 runlog 照样会把凭据带进来
#: （20261106-220903 q01 OpenClaw-Codex 现场：9 个文件、0 token、0 工具调用）。
_ARTIFACT_SKIP_GLOBS: dict[str, tuple[str, ...]] = {
    "OpenClaw-Codex": ("mcp_probe*.mjs", "mcp_list*.mjs", "mcp_call*.mjs",
                       "tools.json", "tmp_tools.json", "mcporter.json"),
}


def _is_runtime_scaffolding(harness: str, *paths: str) -> bool:
    """这份「交付件」其实是跑批平台自己的运行时脚手架吗？"""
    globs = _ARTIFACT_SKIP_GLOBS.get(str(harness or "").strip(), ())
    if not globs:
        return False
    names = [name for name in (Path(str(raw or "")).name for raw in paths) if name]
    return any(fnmatch.fnmatch(name, pat) for name in names for pat in globs)


def _merge_attempt_artifacts(
    current: list[dict[str, Any]], chain: list[dict[str, Any]],
    artifact_dir: Path | None,
) -> list[dict[str, Any]]:
    """把历次派发登记过的交付件并进这一格的清单（同一路径只留一条）。

    交付件是**这一格**的，不是某一次派发的。整题重发沿用同一个产物目录，上一次
    交的文件仍在盘上（``_attempt_manifest`` 记着它），只是没有写进这一轮的工作簿
    行——重发那一轮按自己的 ``t0`` 收产物，上次的 mtime 自然更早。只看当前行会把
    实打实交过的交付件判成"没交"，而含交付件的题（"交付文件"是评分项）会因此
    整维丢掉依据：20261106-220903 q03 DSH 现场——12941 字的纪要就在
    ``02_artifacts/DSH/q03/files/report/`` 里，工作簿的「产物文件路径」却是空的。
    """
    merged = list(current)
    seen = {str(item.get("resolved_path") or "") for item in merged}
    for attempt in chain:
        for entry in attempt.get("artifacts") or []:
            rel = str(entry.get("path") or "").strip()
            if not rel:
                continue
            resolved = (Path(artifact_dir) / rel) if artifact_dir is not None else Path(rel)
            key = str(resolved)
            if key in seen:
                continue
            seen.add(key)
            merged.append({
                "declared_path": rel,
                "resolved_path": key,
                "exists": resolved.exists(),
                "size_bytes": resolved.stat().st_size if resolved.exists() else None,
            })
    return merged


def discover_cell_attempts(harness: str, events_file: Any,
                           *, current_status: str = "",
                           current_reply: str = "") -> list[dict[str, Any]]:
    """这一格的**全部**执行尝试，按发生顺序（含被后来派发覆盖掉的历史留档）。

    以 ``events_file`` 所在目录为起点，收集同题号的 ``qNN*.jsonl``。排序用文件
    修改时间：留档是 ``shutil.copy2`` 复制的，**mtime 跟着原件走**，所以
    ``batch1`` 的 mtime 恰好落在它所属那次执行的时刻，排序结果就是真实发生顺序。

    ``current_status`` 是工作簿那一行（也就是 ``events_file`` 这次执行）的状态；
    留档尝试读不到工作簿行，状态留空——空状态**不构成失败证据**。

    ``current_reply`` 是工作簿那一行的答复正文，只在**当前这一次** 的事件流里
    取不到答复时兜底。它不是另写一套口径：工作簿那一格本来就是 runner 自己写的
    最终输出（有些 harness 的权威 transcript 在会话记录里，事件流只留一条空的
    结束事件；不兜底的话，一格明明「完成、2194 字」，执行链却写成「没有任何一次
    产出实质内容，保留最后一次以如实记录失败」）。
    """
    path = Path(events_file) if events_file else None
    if path is None or not path.is_file():
        return []
    matched = _ATTEMPT_NAME.match(path.stem)
    if not matched:
        return []
    index = int(matched.group("index"))
    run_dir = path.parent

    found: list[dict[str, Any]] = []
    current_name = path.name
    for candidate in sorted(run_dir.glob(f"q{index:02d}*.jsonl")):
        name = _ATTEMPT_NAME.match(candidate.stem)
        if not name or int(name.group("index")) != index:
            continue
        kind = name.group("kind") or ""
        seq = int(name.group("seq") or 0)
        stage = _STAGE_OF_KIND.get(kind, "initial")
        meta = read_run_meta(candidate)
        reply, reply_source = attempt_reply(harness, candidate)
        status = (effective_status(current_status, meta)
                  if candidate.name == current_name and meta else "")
        if not reply.strip() and candidate.name == current_name and current_reply.strip():
            reply, reply_source = current_reply, "trace_workbook"
        try:
            stamp = candidate.stat().st_mtime
        except OSError:
            stamp = 0.0
        found.append({
            "attempt_id": candidate.stem,
            "stage": stage,
            "stage_cn": _STAGE_CN.get(stage, stage),
            "events_file": str(candidate),
            "status": status,
            "outcome": "",
            "evidence": "",
            "reply": reply,
            "reply_chars": len(reply),
            "reply_source": reply_source,
            "model": str(meta.get("model") or ""),
            "session_status": str(meta.get("session_status") or ""),
            "artifacts": _attempt_manifest(run_dir, index, kind, seq),
            "_meta": meta,
            "_mtime": stamp,
        })
    found.sort(key=lambda item: (item["_mtime"], item["attempt_id"]))
    # 阶段名按**时间先后**定，不按文件名（理由见 ``label_dispatch_stages``）：
    # 目录里只有 ``qNN.jsonl`` 时它就是首发，有留档时最早那份才是首发。
    label_dispatch_stages(found)
    # 归因必须用**订正后**的阶段：先按文件名归因，首发会被写成「重跑后产出完整
    # 回复（正常补采）」，补采反而被写成「首发即产出完整回复」。
    for item in found:
        item["outcome"], item["evidence"] = classify_attempt(
            meta=item["_meta"], status=item["status"],
            stage=item["stage"], reply=item["reply"])
    return found


def select_adopted_attempt(attempts: list[dict[str, Any]], *,
                           min_chars: int) -> tuple[int, str]:
    """最终采用哪一次：``(下标, 规则说明)``。

    规则只有一句：**取最近一次产出了实质内容（≥ ``min_chars``）的执行**。
    - 最后一次就有实质内容 → 用它（绝大多数情况）。
    - 最后一次是空答复/失败，而更早某次有完整交付 → 回退用那一次，
      并写明「补采没有产出可评分内容」——这正是"补采不能覆盖此前实质交付"。
    - 一次都没有实质内容 → 保留最后一次，如实记录失败，不伪造交付。
    """
    if not attempts:
        return -1, ""
    last = len(attempts) - 1
    if len(attempts[last]["reply"].strip()) >= min_chars:
        return last, "最后一次执行产出了实质内容，直接采用"
    for i in range(last - 1, -1, -1):
        if len(attempts[i]["reply"].strip()) >= min_chars:
            return i, (f"最后一次执行没有产出可评分内容"
                       f"（{attempts[last]['outcome']}），回退采用第 {i + 1} 次的实质交付")
    return last, "没有任何一次产出实质内容，保留最后一次以如实记录失败"


# --------------------------------------------------------------------------
# Process trace (reasoning / plan / approvals / sub-agents)
# --------------------------------------------------------------------------
# 这些字段原先根本不存在：跑批脚本只把思考的字符数塞进诊断备注，计划（DSH 的
# projections.todos）解析好了又扔掉。现在从 trace 工作簿的「思考与计划」表还原。

#: A cell that is a whole parenthetical remark rather than a list of names, e.g.
#: the marker a runner writes when it could not fetch ``skills.status``.
_NOTE_CELL = re.compile(r"^[（(].*[）)]$")


def _names_or_note(value: Any) -> tuple[list[str], str]:
    """Split a ``numbered()`` cell into names, or recognise it as a bare note."""
    text = _text(value)
    if not text:
        return [], ""
    if _NOTE_CELL.match(text):
        return [], text
    return _split_numbered(text), ""


def reasoning_of(row: TraceRow) -> dict[str, Any]:
    """思考全文。计数优先取明细表实际行数，回退到汇总列的计数。"""
    blocks = [b for b in row.process_blocks if b.kind == KIND_REASONING]
    return {
        "block_count": len(blocks) if blocks else int(row.reasoning_block_count or 0),
        "chars": (sum(len(b.text) for b in blocks) if blocks
                  else int(row.reasoning_chars or 0)),
        "blocks": [{"seq": b.seq, "step": b.step, "text": b.text} for b in blocks],
    }


def plan_of(row: TraceRow) -> dict[str, Any]:
    """计划产物。结构化的项来自明细表；只有汇总列时退化成一行摘要。

    ``snapshots`` 是计划被写入的次数。它是判断 ``status`` 可不可信的唯一依据：
    只写过一次的计划，其 ``pending`` 往往只是「还没回头更新」，而不是「没做」。
    """
    items = [b for b in row.process_blocks if b.kind == KIND_PLAN]
    source = row.plan_source or ("trace_sheet" if items else "none")
    return {
        "source": source,
        "has_plan": bool(items) or source not in ("", "none"),
        "item_count": len(items) if items else int(row.plan_item_count or 0),
        "snapshots": int(row.plan_snapshots or 0),
        "items": [{"content": b.text, "status": b.status} for b in items],
        "summary": row.plan_summary_raw,
    }


def approvals_of(row: TraceRow) -> list[dict[str, Any]]:
    """审批请求。明细表的 ``内容`` 形如 ``工具名 | 原因``，``状态`` 存 id。"""
    found: list[dict[str, Any]] = []
    for block in row.process_blocks:
        if block.kind != KIND_APPROVAL:
            continue
        tool, _, reason = block.text.partition(" | ")
        found.append({"tool": tool.strip(), "reason": reason.strip(), "id": block.status})
    if found:
        return found
    return [{"tool": "", "reason": text, "id": ""}
            for text in _split_numbered(row.approvals_raw)]


def agents_of(row: TraceRow) -> dict[str, Any]:
    """子 Agent 检测结论，含 token / 工具 / skill / 耗时。

    没有子 Agent 时也要给出明确结论和依据，而不是留一个空列让人猜是「没采集」
    还是「没有」。token 是**子 Agent 自己的**量，不含父会话——父会话在
    ``telemetry`` 里。合计口径由 ``TraceRow.billable_tokens_total`` 负责。
    """
    count = int(row.subagent_count or 0)
    if not count:
        return {
            "subagent_count": 0,
            "detected": False,
            "basis": "无派生类工具调用，且平台 meta 未报告子会话或子 Agent 目录",
        }

    # 明细表是细分来源；表缺失（旧工作簿）时退回汇总列，值可能只有计数。
    items = row.subagents
    if items:
        basis = "逐子会话明细（子Agent明细表）：每个子会话的 chat.history/rollout 累计"
        tokens: dict[str, float] | None = {"input": 0.0, "output": 0.0,
                                           "cached_read": 0.0, "total": 0.0}
        tool_calls: float | None = 0.0
        seconds: float | None = 0.0
        skills: list[str] | None = []
        for item in items:
            tokens["input"] += item.input_tokens or 0.0
            tokens["output"] += item.output_tokens or 0.0
            tokens["cached_read"] += item.cached_read_tokens or 0.0
            tokens["total"] += item.total_tokens or 0.0
            tool_calls += item.tool_call_count or 0.0
            seconds += item.seconds or 0.0
            for name in item.skills:
                if name not in skills:
                    skills.append(name)
    else:
        # 只有计数、没有明细（回填前的工作簿）。此时用量是**未知**，不是 0——
        # 报 0 会被读成「派生了但没花钱」，正是这个改动要消除的歧义。
        basis = ("工具调用命中派生类工具名，或平台 meta 报告了子会话/子 Agent 目录"
                 "；子会话明细缺失，用量未采集")
        tokens = tool_calls = seconds = None
        skills = None

    return {
        "subagent_count": count,
        "detected": True,
        "basis": basis,
        "tokens": tokens,
        # 子 Agent 的可计费量（未缓存输入 + 输出）。明细缺失时是 None，不是 0。
        "billable_tokens": row.subagent_billable_tokens,
        "tool_calls": tool_calls,
        "skills": skills,
        "seconds": seconds,
        "items": [
            {
                "id": item.key,
                "label": item.label,
                "status": item.status,
                "seconds": item.seconds,
                "input_tokens": item.input_tokens,
                "output_tokens": item.output_tokens,
                "cached_read_tokens": item.cached_read_tokens,
                "total_tokens": item.total_tokens,
                "billable_tokens": item.billable_tokens,
                "tool_call_count": item.tool_call_count,
                "tool_names": item.tool_names,
                "skills": item.skills,
                # 子会话的思考链路（2026-10-12 加）。老工作簿没有这三列时为空/0，
                # 那是「未采集」——报告里别把它渲染成「这个子 Agent 没思考」。
                "reasoning_block_count": item.reasoning_block_count,
                "reasoning_chars": item.reasoning_chars,
                "reasoning_text": item.reasoning_text,
                # 逐次工具调用，字段与父会话 runlog["tool_calls"] 完全一致。
                # 明细表缺失时是空列表，不是「没调工具」——父会话那边同一条约定。
                "tool_calls": [
                    {"seq": c.seq, "name": c.name, "args": c.args, "result": c.result,
                     "error": c.error, "status": c.status}
                    for c in item.tool_calls
                ],
            }
            for item in items
        ],
    }


def build_runlog(
    row: TraceRow,
    question: Question,
    *,
    harness: str,
    batch_id: str,
    batch_as_of: str,
    time_confounded: bool = False,
    artifact_dir: Path | None = None,
) -> dict[str, Any]:
    """Build one ``harness-runlog/2.2.1`` record."""
    meta = read_run_meta(row.events_file)
    status = effective_status(row.status, meta)

    errors = row.errors
    if status != row.status and meta.get("error") and meta["error"] not in errors:
        # The runner's own error cell was empty for this run; carry the
        # session's error so the report can say why it is not a success.
        errors = errors + [f"session {meta.get('session_status', '')}: {meta['error']}"]

    events = [
        {
            "event": "tool_call",
            "tool_name": call.name,
            "status": call.status,
            "error": call.error,
        }
        for call in row.tool_calls
    ]
    run_id = f"{harness}-{question.task_id}-{row.index:03d}"
    invoked_skills, invoked_note = _names_or_note(row.invoked_skills_raw)
    mentioned_skills, mentioned_note = _names_or_note(row.mentioned_skills_raw)

    artifacts: list[dict[str, Any]] = []
    for raw_path in row.artifacts:
        candidate = Path(raw_path)
        resolved = candidate
        if not candidate.is_absolute() and artifact_dir is not None:
            resolved = Path(artifact_dir) / candidate
        artifacts.append({
            "declared_path": raw_path,
            "resolved_path": str(resolved),
            "exists": resolved.exists(),
            "size_bytes": resolved.stat().st_size if resolved.exists() else None,
        })

    # ---- 执行链（任务 / 运行 / 尝试 / 续跑）----
    # 见本模块「执行链」一节：把这一格的全部尝试还原出来，按规则选定采用版本。
    # 工作簿那一行带 runner 追加的产物清单，摘掉才是模型的答复。
    reply = strip_artifact_block(row.final_output)
    reply_source = "trace_workbook"
    attempt_chain = discover_cell_attempts(harness, row.events_file,
                                           current_status=status,
                                           current_reply=reply)
    adopted_index, adoption_note = select_adopted_attempt(
        attempt_chain, min_chars=config.ATTEMPT_SUBSTANTIVE_CHARS)
    adopted_id = ""
    if attempt_chain:
        adopted_id = str(attempt_chain[adopted_index].get("attempt_id") or "")
        # 当前这一份（工作簿那一行）的附件清单回填到它对应的尝试上。
        current = Path(str(row.events_file)).name if row.events_file else ""
        for item in attempt_chain:
            if not item.get("artifacts") and Path(item["events_file"]).name == current:
                item["artifacts"] = [dict(entry) for entry in artifacts]
        if adopted_index != len(attempt_chain) - 1:
            earlier = str(attempt_chain[adopted_index].get("reply") or "").strip()
            if earlier:
                # 补采／重发把此前的完整交付顶掉了 → 回退采用那一次的答复正文，
                # 但**不拼接**不同尝试的文本（拼接会造出一份从没存在过的答案）。
                reply = earlier
                reply_source = "attempt_chain"
        # 交付件取**这一格**的并集，而不是当前行的，理由见
        # ``_merge_attempt_artifacts``。
        artifacts = _merge_attempt_artifacts(artifacts, attempt_chain, artifact_dir)
    # 平台自己写的运行时脚手架不算交付件（见 ``_ARTIFACT_SKIP_GLOBS``）：老批次
    # 的工作簿列与附件清单里还留着它们，必须在这里排掉，否则凭据照样进报告。
    artifacts = [
        item for item in artifacts
        if not _is_runtime_scaffolding(
            harness, str(item.get("declared_path") or ""),
            str(item.get("resolved_path") or ""))
    ]
    outcome_counts: dict[str, int] = {}
    for item in attempt_chain:
        key = str(item.get("outcome") or "unknown")
        outcome_counts[key] = outcome_counts.get(key, 0) + 1

    # 子 Agent 的逐次调用也证明「这一段执行是可观察的」：实测 Codex 有一题父会话
    # 一次调用都没有、24 次全在子会话里。只看父会话会把这一格判成 ``answer_only``，
    # 于是功能路径 HOLD、失败恢复 HOLD，而原始 trace 里调用记录一条不少。
    subagent_calls = sum(len(item.tool_calls) for item in row.subagents)

    return {
        "schema_version": config.RUNLOG_SCHEMA,
        "run_id": run_id,
        "task_id": question.task_id,
        "harness": harness,
        "batch_id": batch_id,
        "batch_as_of": batch_as_of,
        "time_confounded": time_confounded,
        "trace_visibility": ("full" if (row.tool_calls or events or subagent_calls)
                             else "answer_only"),
        "status": status,
        "trace_status": row.status,
        "final_output": {"reply": reply, "reply_source": reply_source},
        "events": events,
        "errors": errors,
        "artifacts": artifacts,
        "attempts": {
            "count": len(attempt_chain),
            "adopted": adopted_id,
            "adopted_index": (adopted_index + 1) if attempt_chain else 0,
            "selection_rule": adoption_note,
            "reply_source": reply_source,
            "outcomes": outcome_counts,
            "chain": [
                {key: value for key, value in item.items() if not key.startswith("_")}
                for item in attempt_chain
            ],
        },
        "metrics": {
            "latency_seconds": row.latency_seconds,
            "tool_calls": (
                float(len(row.tool_calls)) if row.tool_calls else row.tool_call_count
            ),
            "billable_tokens": row.billable_tokens_total,
            "billable_tokens_parent": row.billable_tokens,
            "billable_tokens_subagent": row.subagent_billable_tokens,
            "retries": row.retries,
        },
        "telemetry": {
            "input_tokens": row.input_tokens,
            "output_tokens": row.output_tokens,
            "cached_read_tokens": row.cached_read_tokens,
            "cached_write_tokens": row.cached_write_tokens,
            "reasoning_tokens": row.reasoning_tokens,
            "total_tokens": row.total_tokens,
            # 子 Agent 的量（后加）。父会话的口径不变，这几个是**额外**花的。
            "subagent_tokens": row.subagent_tokens,
            "subagent_tool_calls": row.subagent_tool_calls,
            "subagent_seconds": row.subagent_seconds,
            "rounds": row.rounds,
            "thread_id": row.thread_id,
            "events_file": row.events_file,
            # 实跑模型。**优先取汇总行的「模型」列**——那是各 runner 从平台自报的
            # 信源直接取证的观测值；meta 兜底只覆盖「runner 走了明细文件那条路」的
            # 情况（DSH 会在 meta.json 顶层写 model，与汇总行同源）。两处都空就是
            # 真取不到，保持空串让下游显示「未标注」，**不回退配置声明值**。
            "model": str(row.model or meta.get("model") or "").strip(),
            "session_status": meta.get("session_status", ""),
            "started_at": row.started_at,
            "ended_at": row.ended_at,
            # DSH 自己算好的会话统计（turns/steps/llmMs/toolMs/ttftMs）。其余平台为空。
            "session_stats": (meta.get("projections") or {}).get("session_stats") or {},
            "user_questions": (meta.get("projections") or {}).get("user_questions") or {},
            "context_pressure": (meta.get("projections") or {}).get("context_pressure") or {},
            "agent_preset": (meta.get("projections") or {}).get("agent_preset") or "",
        },
        "tool_calls": [
            {"seq": c.seq, "name": c.name, "args": c.args, "result": c.result,
             "error": c.error, "status": c.status}
            for c in row.tool_calls
        ],
        "environment": {
            "batch_id": batch_id,
            "source_trace": str(Path(row.events_file).name) if row.events_file else "",
        },
        # ---- 过程轨迹 ----
        # 思考全文只落在这里和报告里，不进 Judge 评分材料（见 judge.build_packet）。
        "reasoning": reasoning_of(row),
        "plan": plan_of(row),
        "approvals": approvals_of(row),
        "agents": agents_of(row),
        "skills": {
            "invoked": invoked_skills,
            "mentioned": mentioned_skills,
            # 单元格是整句说明而非名单时落在这里，避免被当成 skill 名。
            "invoked_note": invoked_note,
            "mentioned_note": mentioned_note,
        },
        # Populated by ``validators.seed_observations`` before the engine runs.
        "validator_observations": {},
    }


def write_runlogs(runlogs: list[dict[str, Any]], path: Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for record in runlogs:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    return path


def read_runlogs(path: Path) -> list[dict[str, Any]]:
    path = Path(path)
    if path.is_dir():
        records: list[dict[str, Any]] = []
        for child in sorted(path.glob("*.jsonl")):
            records.extend(read_runlogs(child))
        return records
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8-sig").splitlines()
        if line.strip()
    ]


# --------------------------------------------------------------------------
# Selftest
# --------------------------------------------------------------------------

def selftest() -> list[str]:
    """执行链口径自检：不联网、不读批次产物。

    三条断言都盯「静默走错」：尝试名解析错会把留档读成不存在；归因判宽了会把
    Agent 的失败写成「环境故障」，判窄了会把用户中断写成 Agent 失败；采用规则
    写反了会让补采的空答复顶掉此前的完整交付——而这三件事都不会抛异常。
    """
    problems: list[str] = []

    def expect(condition: bool, message: str) -> None:
        if not condition:
            problems.append(message)

    parsed = {
        "q07": (7, "", 0),
        "q07.batch2": (7, "batch", 2),
        "q07.attempt1": (7, "attempt", 1),
        "q07.resume3": (7, "resume", 3),
        "q07.batch1-2": (7, "batch", 1),
    }
    for stem, (index, kind, seq) in parsed.items():
        match = _ATTEMPT_NAME.match(stem)
        expect(match is not None, f"尝试名 {stem} 解析不出来")
        if match:
            expect((int(match.group("index")), match.group("kind") or "",
                    int(match.group("seq") or 0)) == (index, kind, seq),
                   f"尝试名 {stem} 解析错位：{match.groups()}")
    expect(_ATTEMPT_NAME.match("q7x") is None, "非尝试文件名被当成了尝试留档")
    expect(_STAGE_OF_KIND.get("batch") == "batch"
           and _STAGE_OF_KIND.get("attempt") == "retry",
           "阶段映射被改动：瞬时重试与整题补采会被混为一谈")

    # 阶段名按时间先后定，不按文件名：留档 ``batchK`` 装的是**更早**那一轮，
    # 按名字认会把首发写成「整题重发（补采）」、把补采写成「首发」。
    chain = label_dispatch_stages([
        {"stage": "initial", "stage_cn": "首发", "attempt_id": "q07.batch1"},
        {"stage": "initial", "stage_cn": "首发", "attempt_id": "q07"},
    ])
    expect([c["stage"] for c in chain] == ["initial", "batch"],
           f"派发链的阶段没按时间先后排：{[c['stage'] for c in chain]}")
    expect(chain[0]["stage_cn"] == "首发" and "补采" in chain[1]["stage_cn"],
           "阶段中文名与阶段对不上")
    single = label_dispatch_stages([{"stage": "initial", "stage_cn": "首发"}])
    expect(single[0]["stage"] == "initial",
           "目录里只有 qNN.jsonl 时它就该是首发，不该被标成重跑")
    mixed = label_dispatch_stages([
        {"stage": "retry", "stage_cn": "同次派发内瞬时重试"},
        {"stage": "initial", "stage_cn": "首发"},
        {"stage": "batch", "stage_cn": "整题重发（补采）"},
    ])
    expect([c["stage"] for c in mixed] == ["retry", "initial", "batch"],
           "同次派发内的瞬时重试被算进了派发序号")

    def attempt(reply: str, outcome: str = "completed", attempt_id: str = "q07") -> dict[str, Any]:
        return {"attempt_id": attempt_id, "reply": reply, "outcome": outcome,
                "stage_cn": "首发", "artifacts": []}

    short, long = "没答上来", "答" * 300
    index, note = select_adopted_attempt([attempt(long)], min_chars=200)
    expect(index == 0 and "直接采用" in note, "唯一一次有内容却没有被采用")
    index, note = select_adopted_attempt(
        [attempt(long), attempt(short, "env_failure", "q07.batch1")], min_chars=200)
    expect(index == 0 and "回退采用" in note,
           "补采的空答复顶掉了此前的完整交付——这正是 #4 要防的事")
    index, _ = select_adopted_attempt(
        [attempt(short), attempt(long, "normal_recollection", "q07.batch1")], min_chars=200)
    expect(index == 1, "最后一次有内容时没有采用最后一次")
    index, note = select_adopted_attempt(
        [attempt(short, "env_failure"), attempt("", "env_failure")], min_chars=200)
    expect(index == 1 and "保留最后一次" in note, "全无内容时没有保留最后一次")
    expect(select_adopted_attempt([], min_chars=200) == (-1, ""), "空链没有安全返回")

    cases = [
        (dict(meta={"session_aborted": True}, status="失败", stage="initial",
                  reply=""), "user_interrupt"),
        (dict(meta={"session_status": "failed", "error": "HTTP 502 gateway"},
              status="失败", stage="initial", reply=""), "env_failure"),
        (dict(meta={"spawn_error": True}, status="失败", stage="initial",
                  reply=""), "env_failure"),
        (dict(meta={"session_status": "error", "error": "tool crashed"},
              status="失败", stage="initial", reply=""), "agent_failure"),
        (dict(meta={}, status="完成", stage="batch", reply="完整回答"), "normal_recollection"),
        (dict(meta={}, status="完成", stage="retry", reply="完整回答"), "completed"),
        (dict(meta={}, status="完成", stage="initial", reply="完整回答"), "completed"),
        # 留档尝试读不到工作簿那一行，status 是空的。空状态**不是**失败证据——
        # 否则每一次健康的补采都会被判成 Agent 失败。
        (dict(meta={}, status="", stage="initial", reply="完整回答"), "completed"),
        (dict(meta={}, status="完成", stage="initial", reply=""), "unknown"),
    ]
    for kwargs, want in cases:
        got, _why = classify_attempt(**kwargs)
        expect(got == want, f"归因判错：{kwargs} → {got}，应为 {want}")
    return problems
