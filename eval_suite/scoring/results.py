"""The assembled evaluation result set, shared by both report writers.

``EvalResults`` is a plain container: the pipeline fills it, the report writers
read it, and neither has to know how the other works.  Keeping it separate also
means the reports can be regenerated from a frozen ``eval_out/<ts>/`` directory
without re-running the judges.

Evidence is registered here rather than in a report, because both the Excel
evidence sheet and the HTML drill-down must cite the *same* evidence IDs.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

from eval_suite.ingest.compile_rubrics import TaskBundle
from eval_suite.layer1.judge import Consensus, JudgeOutput
from eval_suite.layer1.metrics import RunMetrics
from eval_suite.scoring.scoring import HardGateFinding, RunScore
from eval_suite.ingest.testset import Question

#: Perspectives, in report order.
PERSPECTIVES = ("P1", "P2")

PERSPECTIVE_TITLE = {
    "P1": "审阅一：结果审定与条件评分",
    "P2": "审阅二：能力维度与统一覆盖评分",
}


@dataclass
class EvidenceRecord:
    evidence_id: str
    run_id: str
    task_id: str
    harness: str
    dimension: str
    also_dimensions: list[str] = field(default_factory=list)
    evidence_type: str = ""
    source_file: str = ""
    source_sheet: str = ""
    source_locator: str = ""
    path: str = ""
    quote: str = ""
    stance: str = "支持"
    as_of: str = ""
    verified: str = "否"
    verify_result: str = ""
    credibility: str = "待核验"
    limitation: str = ""
    cited_count: int = 0

    def to_row(self) -> dict[str, Any]:
        return {
            "证据ID": self.evidence_id,
            "运行ID": self.run_id,
            "任务ID": self.task_id,
            "平台": self.harness,
            "对应维度": self.dimension,
            "亦用于维度": "、".join(self.also_dimensions),
            "证据类型": self.evidence_type,
            "证据来源文件": self.source_file,
            "来源工作表": self.source_sheet,
            "源记录定位": self.source_locator,
            "文件名及相对路径": self.path,
            "关键证据摘录": self.quote,
            "支持或反驳": self.stance,
            "数据时点": self.as_of,
            "是否完成后置核验": self.verified,
            "核验结果": self.verify_result,
            "证据可信状态": self.credibility,
            "缺口或限制": self.limitation,
            "被引用次数": self.cited_count,
        }


@dataclass
class RunRecord:
    """One harness run on one question, with everything needed to report it."""

    run_id: str
    harness: str
    task_id: str
    runlog: dict[str, Any]
    metrics: RunMetrics
    validator_dims: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Layer 2 过程分（``metric_id -> 过程维度结论``）。与 ``validator_dims`` 分开
    #: 存：前者是"结果侧确定性检查"，后者是"执行过程"。九维合成时只有 L2 三维
    #: 读这里，其余六维完全不受影响。
    process_dims: dict[str, dict[str, Any]] = field(default_factory=dict)
    judge_outputs: dict[str, JudgeOutput] = field(default_factory=dict)
    consensus: dict[str, Consensus] = field(default_factory=dict)
    #: Perspective key -> score, because the two perspectives weigh differently.
    scores: dict[str, RunScore] = field(default_factory=dict)
    hardgates: list[HardGateFinding] = field(default_factory=list)
    #: 首次失败画像（``failure_profile.profile_failures``）。确定性、视角无关：
    #: 「第几次调用失败、第几次才成功」是序列事实，不是评委判断。
    failure_profile: dict[str, Any] = field(default_factory=dict)
    question: Question | None = None
    bundle: TaskBundle | None = None
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error

    def score_for(self, perspective: str) -> RunScore | None:
        return self.scores.get(perspective)

    def judge_for(self, judge_id: str) -> JudgeOutput | None:
        return self.judge_outputs.get(judge_id)


@dataclass
class EvalResults:
    batch_id: str = ""
    batch_as_of: str = ""
    generated_at: str = ""
    questions: dict[str, Question] = field(default_factory=dict)
    bundles: dict[str, TaskBundle] = field(default_factory=dict)
    records: list[RunRecord] = field(default_factory=list)
    #: Perspective key -> per-platform summary rows (``scoring.platform_summary``).
    perspectives: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    #: Objective measurements, keyed by harness.
    metrics_by_harness: dict[str, dict[str, Any]] = field(default_factory=dict)
    diagnostics: dict[str, Any] = field(default_factory=dict)
    judge_bindings: list[dict[str, Any]] = field(default_factory=list)
    prompt_version: str = ""
    evidence: list[EvidenceRecord] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    #: Layer 1B 汇总视图（:mod:`eval_suite.layer1.listwise`）：三个 Agent 一次对比的计数
    #: 结论。空字典表示本批没有可比较的组，报告据此显示"未产出"而不是显示 0——
    #: "没有比较"与"比较结果是零"在报告上是两件事。
    listwise: dict[str, Any] = field(default_factory=dict)
    #: Layer 1C 一致性复核产物（:mod:`eval_suite.layer1.consistency`）：逐（比较组 × 维度）
    #: 的复核结论与六类异常。空字典表示本批未跑 1C 或首轮未封存。它是方案 §11 的
    #: 「相对比较与绝对评分一致性复核」入口，报告据此成表，**只发现异常、不改分**。
    consistency: dict[str, Any] = field(default_factory=dict)
    #: 各层门禁状态：Layer 3A 准入、Layer 2 过程、Layer 3B 可信性与发布门禁。
    #: 报告把它们与质量结论并列展示（方案 §16），避免读者只看分数不看有效性。
    layer_status: dict[str, Any] = field(default_factory=dict)

    def by_harness(self) -> dict[str, list[RunRecord]]:
        out: dict[str, list[RunRecord]] = {}
        for record in self.records:
            out.setdefault(record.harness, []).append(record)
        return out

    def evidence_by_run(self) -> dict[str, list[EvidenceRecord]]:
        out: dict[str, list[EvidenceRecord]] = {}
        for item in self.evidence:
            out.setdefault(item.run_id, []).append(item)
        return out


#: Root causes that mean the frozen Gold could not support a field-level
#: comparison, as opposed to a run simply getting a fact wrong.
GOLD_GAP_CAUSES = {"GOLD_SCOPE_INCOMPLETE", "GOLD_COMPARISON_MISSING"}

#: 正确性停在 ``unknown`` 时，每条根因对应的一句解释。
#:
#: 放在这里而不是散进两种报告里：Excel 与 HTML 都要说同一件事，而「这一维为什么
#: 没分」是读者最会追问的一句。``GOLD_TIME_CONFOUNDED`` **不在** ``GOLD_GAP_CAUSES``
#: 里（它表示冻结 Gold 与本批不同期，是「这把尺子不适用」而不是「尺子有缺口」），
#: 但它同样是「这维没分」的原因，所以两份清单在报告里合并成一段输出。
GOLD_GAP_REASONS = {
    "GOLD_TIME_CONFOUNDED": "冻结 Gold 的时点与本批不同期（它停在 2026-09-15），按纪律不得拿来判本批的答案",
    "GOLD_SCOPE_INCOMPLETE": "冻结 Gold 只标注为 partial，而冻结引擎的 gold_gate 只接受完整 Gold",
    "GOLD_COMPARISON_MISSING": "回答里的可核数值主张少于 2 条，或该题没有可用的 Gold",
    "GOLD_DYNAMIC_NOT_AUTHORITATIVE": (
        "对照来源是另一个 Agent 的作答（非独立真值）：「其中没有这个数」"
        "不构成事实错误，须转人工待核"
    ),
}


def weight_range(weights: set[float]) -> str:
    """``40`` when the dimension weighs the same everywhere, else ``25–40``.

    A dimension does not carry one weight across the batch: correctness is 40 on
    ARCH-DATA, 25 on ARCH-SCREEN and 20 on ARCH-RESEARCH, so any single number
    offered as "the" weight would be wrong for part of what it summarises.
    """
    if not weights:
        return "未知"
    if len(weights) == 1:
        return f"{next(iter(weights)):g}"
    return f"{min(weights):g}–{max(weights):g}"


def gold_scope_note(results: "EvalResults") -> str:
    """Disclose the weight ``correctness`` could not cover, and why.

    The frozen pack marks most Smoke12 Gold snapshots ``partial`` -- the fact set
    is frozen but its time-point provenance is not -- and the frozen engine's
    ``gold_gate`` scores correctness against nothing but complete Gold.  On every
    scorecard correctness carries the largest weight, so leaving it unscored is
    not a footnote: it is a large block of weight redistributed across the
    remaining dimensions, and a reader comparing platforms needs to know that.

    The tempting shortcut is to seed ``calibration_gold_complete: true`` and let
    the field-level comparison proceed; that would manufacture a full-weight
    score on a Gold the pack itself declares insufficient, so the gap is
    disclosed instead.

    Derived from the frozen per-dimension verdicts rather than recorded at
    evaluation time, so the cheap deterministic ``report`` re-run keeps the
    disclosure alongside the numbers it explains.  Shared by both report
    formats, which is why it lives here rather than in either of them.

    现在多了一件事要说：本批可能**没有**用冻结 Gold 判正确性，而是用了本批同期
    取来的 Gold（独立重拓的，或 Gold 生成者 Claude 的作答——见
    ``gold_adapter`` 的三条来路）。那就必须写明用的是哪一把尺子，否则读者会把
    「与 Claude 的作答一致」误读成「与事实一致」。来源取自
    ``diagnostics['Gold对照']``，缺这一步时退回纯缺口披露。
    """
    runs: set[str] = set()
    by_cause: dict[str, set[str]] = {}
    weights: set[float] = set()
    for record in results.records:
        score = record.score_for("P1")
        if score is None:
            continue
        for dimension in score.dimensions:
            if dimension.dimension != "L1_CORRECTNESS":
                continue
            causes = sorted(
                set(dimension.validator_root_causes or ()) & set(GOLD_GAP_REASONS)
            )
            if not causes:
                continue
            runs.add(record.run_id)
            weights.add(float(dimension.weight))
            # 一格可能同时挂着两条根因（例如「同期闸拦下」又「可核项太少」），
            # 两条都记——按一条记会让人以为另一种情况没发生。
            for cause in causes:
                by_cause.setdefault(cause, set()).add(record.task_id)
    if not runs:
        return ""
    parts = [
        f"正确性维度共 {len(runs)} 次运行不可评分（该维度权重 "
        f"{weight_range(weights)}/100）。**缺口一律不按 0 分填充**，正式分按实际"
        "可评分权重归一，逐维清单见「不可评分维度」一行。"
    ]
    for cause in sorted(by_cause):
        tasks = sorted(by_cause[cause])
        parts.append(f"{GOLD_GAP_REASONS[cause]}：{len(tasks)} 道题"
                     f"（{'、'.join(tasks)}）。")
    footing = (results.diagnostics or {}).get("Gold对照") or {}
    if footing.get("动态Gold题数"):
        model = footing.get("动态Gold来源模型") or "未标注"
        parts.append(
            f"本批正确性对照用的是「{footing.get('动态Gold来源harness') or 'Claude'} "
            f"动态 Gold」（来源模型 {model}，{footing['动态Gold题数']} 题）：它由 Gold "
            "生成者与三个被测平台**同刻**作答得到，同期，但它是另一个 Agent 的作答、"
            "不是独立取数——与它一致不等于与事实一致，分数只宜作平台间的相对参照。"
        )
    if footing.get("独立重拓Gold题数"):
        parts.append(f"另有 {footing['独立重拓Gold题数']} 道题用了独立重拓的 Gold。")
    return "".join(parts)


# --------------------------------------------------------------------------
# Evidence registration
# --------------------------------------------------------------------------

#: Sheets of the trace workbook a quote can be checked against: ``汇总`` holds
#: each run's final answer, ``工具调用明细`` its per-call record.
ANSWER_SHEET = "汇总"
TOOL_SHEET = "工具调用明细"

#: Dimensions whose validator verdict is read off the tool-call record rather
#: than the answer text, so their evidence points at the other sheet.
#: 正式口径 ``metric_id``（``record.validator_dims`` 的键）。
_TOOL_DERIVED = {"L2_FUNCTIONAL_PATH", "L2_RECOVERY", "L2_EFFICIENCY"}

def build_evidence(
    records: Sequence[RunRecord], *, source_file: str = "", source_sheet: str = ""
) -> list[EvidenceRecord]:
    """Register every citable excerpt once, with a stable ID.

    Judge excerpts are deduplicated by quote text within a dimension, so the
    same passage quoted by both judges becomes one evidence record whose
    citation count reflects both.

    Each row also records *where* the excerpt can be checked: the trace workbook
    the run was normalised from, the sheet it lives on, and the locator within
    that sheet.  Without the file the sheet is only nominally a register -- a
    reviewer holding a quote has no way to open the source and confirm it.
    """
    out: list[EvidenceRecord] = []
    for record in records:
        seen: dict[tuple[str, str], EvidenceRecord] = {}
        environment = record.runlog.get("environment") or {}
        trace_file = str(environment.get("source_workbook") or "") \
            or str(environment.get("source_trace") or "") or source_file

        def register(
            dimension: str,
            quote: str,
            evidence_type: str,
            *,
            locator: str,
            stance: str = "支持",
            limitation: str = "",
            sheet: str = ANSWER_SHEET,
        ) -> None:
            quote = (quote or "").strip()
            if not quote:
                return
            key = (dimension, quote[:200])
            existing = seen.get(key)
            if existing is not None:
                existing.cited_count += 1
                return
            item = EvidenceRecord(
                evidence_id=f"EV-{record.run_id}-{dimension[:3].upper()}-{len(seen) + 1:02d}",
                run_id=record.run_id,
                task_id=record.task_id,
                harness=record.harness,
                dimension=dimension,
                evidence_type=evidence_type,
                source_file=trace_file,
                source_sheet=source_sheet or sheet,
                source_locator=locator,
                quote=quote[:500],
                stance=stance,
                as_of=str(record.runlog.get("batch_as_of") or ""),
                limitation=limitation,
                cited_count=1,
            )
            seen[key] = item
            out.append(item)

        for judge_id, output in sorted(record.judge_outputs.items()):
            for dimension, judged in sorted(output.dimensions.items()):
                for entry in judged.evidence:
                    register(
                        dimension,
                        str(entry.get("quote") or ""),
                        f"Judge原文摘录/{entry.get('source') or '答案正文'}",
                        locator=f"{judge_id}:{output.model}",
                        limitation="" if judged.status == "scored" else judged.status,
                    )

        for dimension, row in sorted(record.validator_dims.items()):
            evidence_text = str(row.get("evidence") or "").strip()
            if not evidence_text:
                continue
            register(
                dimension,
                evidence_text,
                "确定性校验器结论",
                locator=str(row.get("check_ids", [""])[0] if row.get("check_ids") else ""),
                stance="支持" if row.get("status") == "pass" else "反驳",
                limitation="" if row.get("status") == "pass" else str(row.get("status")),
                sheet=TOOL_SHEET if dimension in _TOOL_DERIVED else ANSWER_SHEET,
            )

        for item in seen.values():
            item.also_dimensions = sorted(
                {
                    other.dimension
                    for key, other in seen.items()
                    if other is not item and other.quote == item.quote
                }
            )
    return out
