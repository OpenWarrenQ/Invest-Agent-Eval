"""Read human-corrected result workbooks back into the score grid.

The first report pass is deliberately automatic: judges score, the script
composes, and ``06_分歧与人工裁决`` / ``07_HardGate裁决`` are written with empty
review columns.  Reviewers then fill those two sheets.  This module is the
return path -- it consumes the reviewed workbooks, applies the decisions to a
copy of the frozen ``eval_results`` view, and leaves the original JSON and the
original automatic workbooks untouched.

Two details are easy to get wrong and are therefore explicit here:

* ``06``'s final score column is ``调整后分数``.  It may already include a
  formula-level correction (notably the Layer-2 efficiency process score), so
  it outranks the free-text ``人工决定`` / ``人工分`` columns when present.
* ``07``'s score columns are run-level percentages, while ``06``'s are
  dimension-level 0--5 scores.  They are parsed separately and never mixed.

The output of :func:`apply_to_results` is a diagnostics block used by the HTML
report.  In particular it keeps the automatic-versus-reviewed platform ranking
so a reader can see which places moved because of human review.
"""
from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from openpyxl import load_workbook

from eval_suite.core import config
from eval_suite.report import naming as NAMING


#: 输出用的中文名。唯一出处是 :mod:`eval_suite.report.naming`——两处各存一份，
#: 迟早有一处忘记改。
PERSPECTIVE_CN = dict(NAMING.PERSPECTIVE_CN)
_PERSPECTIVE_TITLES = dict(PERSPECTIVE_CN)


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _to_float(value: Any) -> float | None:
    """Parse a score cell without treating ``—`` / ``不适用`` as zero."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return None if number != number else number  # NaN
    text = str(value).strip().replace(",", "").replace("，", "")
    if not text or text.lower() in {"nan", "none", "null", "n/a", "na", "-", "—", "/"}:
        return None
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    return float(match.group()) if match else None


def _round_score(value: float | None) -> float | None:
    return None if value is None else round(float(value), 4)


#: 识别「这份工作簿属于哪个审阅视角」时认的标记。
#: 本仓自己的产出用「审阅一/审阅二」；**人工给的输入件**历史上叫「视角一/视角二」，
#: 一直都得认——换个说法就不认，等于把评审人的表判成"来路不明"。
_PERSPECTIVE_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("P1", ("审阅一", "视角一")),
    ("P2", ("审阅二", "视角二")),
)


def infer_perspective(path: Path) -> str:
    """Infer P1/P2 from the workbook name, tolerating old and new labels."""
    name = Path(path).name
    for perspective, markers in _PERSPECTIVE_MARKERS:
        if any(marker in name for marker in markers) or re.search(
                rf"(?<![A-Za-z0-9]){perspective}(?![0-9])", name, re.I):
            return perspective
    raise ValueError(
        "无法从文件名识别审阅视角（需要“审阅一/P1”或“审阅二/P2”，"
        f"历史名“视角一/视角二”亦可）：{name}")


def discover(run_reports: Path) -> list[Path]:
    """Find reviewed workbooks next to automatic reports.

    Prefer files explicitly marked as the nine-dimension efficiency correction;
    fall back to any non-temporary workbook whose name identifies a perspective.
    Old automatic workbooks (``v1.0`` without the correction marker) are not
    candidates unless they are the only identifiable ones.

    本工具自己导出的 ``..._人工修正版-视角X...`` 或 ``..._manual_review...``
    必须排除：否则第二次运行会把上次的结果当成新的人工表，读回来的分数再"修正"一次。
    """
    reports = Path(run_reports)
    candidates: list[Path] = []
    if not reports.is_dir():
        return candidates
    for path in reports.iterdir():
        if not path.is_file() or path.suffix.lower() != ".xlsx" or path.name.startswith("~$"):
            continue
        stem_lower = path.stem.lower()
        if "人工修正版" in path.name or "_manual_review" in stem_lower:
            # Our own previous manual-review exports must not be fed back as
            # fresh reviewer input on the next run.
            continue
        try:
            infer_perspective(path)
        except ValueError:
            continue
        candidates.append(path)
    marked = [p for p in candidates if "九维效率修正" in p.name or "人工修正" in p.name]
    pool = marked or candidates
    # 同一视角可能同时留着 v1.0 / v1.1 / v1.2：只取最新的一份，避免
    # "后一份覆盖前一份"的告警变成默认行为。
    latest: dict[str, Path] = {}
    for path in sorted(pool, key=lambda p: p.stat().st_mtime, reverse=True):
        latest.setdefault(infer_perspective(path), path)
    return sorted(latest.values(), key=lambda p: p.name)


def report_label(paths: Sequence[Path]) -> str:
    """Derive an ASCII file label from the reviewed workbook names.

    Chinese test-set names and reviewer markers are reduced to their ASCII
    fragments, and the suffix is always ``manual_review``.  When nothing ASCII
    remains, the label is simply ``manual_review``.
    """
    stem = ""
    prefixes = "|".join(re.escape(p) for p in NAMING.REPORT_STEM_PREFIXES)
    for path in paths:
        name = Path(path).stem
        # Reviewers often rename our own deliverable to include a perspective
        # marker. Strip the known prefix before building a new label.
        name = re.sub(rf"^(?:{prefixes})[_-]?", "", name, flags=re.I).strip()
        name = re.sub(r"^[（(][^）)]*[）)]", "", name).strip()
        name = re.split(r"[-_]?[（(]?(?:审阅|视角)[一二](?:结果明细)?[）)]?",
                       name, maxsplit=1)[0]
        name = re.sub(r"-九维效率修正$", "", name)
        name = re.sub(r"_v\d+(?:\.\d+)*$", "", name)
        if name:
            stem = name
            break
    slug = NAMING.report_label_slug(stem)
    return f"{slug}_manual_review" if slug else "manual_review"


@dataclass
class DimensionFix:
    perspective: str
    adjudication_id: str = ""
    run_id: str = ""
    task_id: str = ""
    harness: str = ""
    dimension_cn: str = ""
    dimension: str = ""
    primary: float | None = None
    secondary: float | None = None
    difference: float | None = None
    before: float | None = None
    after: float | None = None
    human_score: float | None = None
    decision: str = ""
    review_status: str = ""
    reviewer: str = ""
    review_note: str = ""
    processing_note: str = ""
    source: str = ""

    #: Resolved by :func:`_resolve_target`.
    target: float | None = None
    target_source: str = ""
    applied: bool = False
    old_score: float | None = None
    skip_reason: str = ""
    row_number: int = 0

    @property
    def reviewed(self) -> bool:
        return bool(self.decision or self.review_status) and self.decision not in {
            "待审核", "待人工裁决", "pending", "PENDING",
        }

    @property
    def changed(self) -> bool:
        if not self.applied:
            return False
        if self.old_score is None or self.target is None:
            return self.old_score != self.target
        return abs(float(self.old_score) - float(self.target)) > 1e-9

    def to_json(self) -> dict[str, Any]:
        return {
            "视角": self.perspective,
            "来源文件": self.source,
            "工作表行": self.row_number,
            "裁决ID": self.adjudication_id,
            "运行ID": self.run_id,
            "任务ID": self.task_id,
            "平台": self.harness,
            "评分维度": self.dimension_cn,
            "维度ID": self.dimension,
            "修订前": self.old_score,
            "修订后": self.target,
            "原始调整前": self.before,
            "原始调整后": self.after,
            "人工分": self.human_score,
            "人工决定": self.decision,
            "审核状态": self.review_status,
            "审核人": self.reviewer,
            "审核备注": self.review_note,
            "处理说明": self.processing_note,
            "取分依据": self.target_source,
            "是否应用": self.applied,
            "是否改变": self.changed,
            "跳过原因": self.skip_reason,
        }


@dataclass
class HardGateFix:
    perspective: str
    hardgate_id: str = ""
    run_id: str = ""
    task_id: str = ""
    harness: str = ""
    level: str = ""
    trigger_rule: str = ""
    decision_raw: str = ""
    human_decision: str = "pending"
    decision_label: str = ""
    before: float | None = None
    after: float | None = None
    reviewer: str = ""
    review_note: str = ""
    processing_note: str = ""
    source: str = ""
    applied: bool = False
    old_decision: str = ""
    skip_reason: str = ""
    row_number: int = 0

    @property
    def changed(self) -> bool:
        return self.applied and self.old_decision != self.human_decision

    def to_json(self) -> dict[str, Any]:
        return {
            "视角": self.perspective,
            "来源文件": self.source,
            "工作表行": self.row_number,
            "HardGate裁决ID": self.hardgate_id,
            "运行ID": self.run_id,
            "任务ID": self.task_id,
            "平台": self.harness,
            "候选等级": self.level,
            "触发规则": self.trigger_rule,
            "原始人工裁决": self.decision_raw,
            "归一化裁决": self.human_decision,
            "人工决定": self.decision_label,
            "修订前裁决": self.old_decision,
            "调整前分": self.before,
            "调整后分": self.after,
            "审核人": self.reviewer,
            "审核备注": self.review_note,
            "处理说明": self.processing_note,
            "是否应用": self.applied,
            "是否改变": self.changed,
            "跳过原因": self.skip_reason,
        }


@dataclass
class ReviewedRun:
    """工作簿里**已经定稿**的那一行分数。

    ``06``/``07`` 只记「这一格人工改成了什么」；总分的算法仍由脚本重放。可人工
    会把改动记在表外（例如逐题核验 ``正确性`` 后直接改 ``04``，或把首次失败扣分
    按归因重算后直接改 ``03``）。那种情况下脚本重放出来的总分与工作簿自己的
    ``正式最终分`` 会差一截。本类是「原样采纳」通道：把工作簿的定稿值读回来，
    不再重算，使 HTML 与工作簿逐位对齐。
    """

    run_id: str
    raw: float | None = None
    penalty: float | None = None
    capped: float | None = None
    official: float | None = None
    available_weight: float | None = None
    gate_level: str = ""
    dimensions: dict[str, float] = field(default_factory=dict)


@dataclass
class ManualFixBundle:
    paths: list[Path] = field(default_factory=list)
    by_perspective: dict[str, Path] = field(default_factory=dict)
    dimensions: dict[str, list[DimensionFix]] = field(default_factory=dict)
    hardgates: dict[str, list[HardGateFix]] = field(default_factory=dict)
    #: 视角 -> 运行ID -> 定稿值（``--adopt-reviewed`` 用；默认不读）。
    reviewed: dict[str, dict[str, ReviewedRun]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def stats(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for perspective in ("P1", "P2"):
            dims = self.dimensions.get(perspective, [])
            gates = self.hardgates.get(perspective, [])
            dim_reviewed = [f for f in dims if f.reviewed]
            dim_applied = [f for f in dims if f.applied]
            gate_applied = [f for f in gates if f.applied]
            out[perspective] = {
                "视角": PERSPECTIVE_CN[perspective],
                "来源文件": str(self.by_perspective.get(perspective, "")),
                "06读取行数": len(dims),
                "06已审行数": len(dim_reviewed),
                "06已应用维度数": len(dim_applied),
                "06分数改变数": sum(1 for f in dim_applied if f.changed),
                "06待审核数": sum(1 for f in dims if not f.reviewed),
                "06跳过数": sum(1 for f in dims if f.skip_reason),
                "07读取行数": len(gates),
                "07已应用数": len(gate_applied),
                "07确认P0": sum(1 for f in gate_applied if f.human_decision == "confirmed" and f.level == "P0"),
                "07确认P1": sum(1 for f in gate_applied if f.human_decision == "confirmed" and f.level == "P1"),
                "07驳回数": sum(1 for f in gate_applied if f.human_decision == "rejected"),
                "07证据不足数": sum(1 for f in gate_applied if f.human_decision == "insufficient_evidence"),
                "07待裁决数": sum(1 for f in gate_applied if f.human_decision == "pending"),
                "效率维度应用数": sum(
                    1 for f in dim_applied
                    if f.dimension == "L2_EFFICIENCY" or f.dimension_cn == "执行效率"
                ),
            }
        return out


def _header_map(row: Sequence[Any]) -> dict[str, int]:
    out: dict[str, int] = {}
    for index, value in enumerate(row):
        text = _text(value)
        if text and text not in out:
            out[text] = index
    return out


def _cell(row: Sequence[Any], headers: Mapping[str, int], *names: str) -> Any:
    for name in names:
        index = headers.get(name)
        if index is not None and index < len(row):
            value = row[index]
            if value not in (None, ""):
                return value
    return None


def _dimension_id(name: str) -> str:
    text = _text(name)
    if not text:
        return ""
    if text in config.DIMENSIONS:
        return text
    for metric_id, label in config.DIMENSION_CN.items():
        if text == label:
            return metric_id
    # Tolerate a label with a parenthetical suffix, e.g. "执行效率（L2）".
    for metric_id, label in config.DIMENSION_CN.items():
        if text.startswith(label):
            return metric_id
    return config.to_metric_id(text) or ""


def _target_from_decision(fix: DimensionFix) -> tuple[float | None, str]:
    """Resolve the score that should be *used*, not merely displayed."""
    # 「保留不可评分」是审核人明确写下的结论：这一格本次不给分、维持原状。
    # 定稿交付版把它写在「审核状态」里，而把「调整后分数」留空——「留空」本身与
    # 「这行还没填」无法区分，所以不能只按留空判断：一旦落到下面的决定文本
    # （“接受均值”），缺证维度就会被补出一个分数，等于把「没证据」改成「有分」。
    if "保留不可评" in fix.review_status:
        return None, "人工保留不可评分"
    # 调整后分数 is the reviewed workbook's final arithmetic.  For efficiency it
    # already carries the process-score correction, so it must win over the
    # free-text decision (which still records the judge-facing decision).
    if fix.after is not None:
        return _round_score(fix.after), "调整后分数"
    if fix.human_score is not None:
        return _round_score(fix.human_score), "人工分"

    decision = fix.decision.strip()
    lowered = decision.lower()
    if not decision or decision in {"待审核", "待人工裁决"} or "待审核" in fix.review_status:
        return None, "待审核"
    if "不适用" in decision or "无需" in decision or "不新增评分行" in fix.processing_note:
        return None, "人工标注不适用"
    if "采用primary" in lowered or "采用 primary" in lowered:
        return _round_score(fix.primary), "采用Primary"
    if "采用secondary" in lowered or "采用 secondary" in lowered:
        return _round_score(fix.secondary), "采用Secondary"
    if "均值" in decision:
        if fix.primary is not None and fix.secondary is not None:
            return round((fix.primary + fix.secondary) / 2, 4), "主辅裁判均值"
        return _round_score(fix.primary if fix.primary is not None else fix.secondary), "单侧有效分"
    # "维持3分" / "调整为4分" / "人工指定" + 人工分（后者已在上面处理）.
    if fix.human_score is None:
        match = re.search(r"(?:维持|调整为|定为|取)\s*(-?\d+(?:\.\d+)?)", decision)
        if match:
            return float(match.group(1)), "人工决定文本"
    return None, "无可解析分数"


#: 单份「评测结果」工作簿里，同一个 ``03``/``04``/``06``/``07`` 页按「视角」列堆了
#: P0 / P1 / P2 三块。回读时必须**只认本视角那一块**：P1 取 ``P1``、P2 取 ``P2``。
#: ``P0`` 是 P1 全维网格的同义块（内容逐位相同），但在同一页里与 ``P1`` **并存**；
#: 两块一起收会让同一个运行ID 被后一块覆盖——两边数值一样时看不出来，改过一边
#: 之后就变成"改的没生效"。所以这里挑一块，而不是把两块并起来。
_REVIEW_VIEW = {"P1": "P1", "P2": "P2"}
#: 本视角自己的标签不在、只有同义块在时改用它（只导出了 P0 块的老产物）。
_REVIEW_VIEW_FALLBACK = {"P1": "P0"}


def _view_tag(rows: Sequence[Sequence[Any]], headers: Mapping[str, int],
              perspective: str) -> str | None:
    """本页该按哪个「视角」标签取数；没有「视角」列（旧的两份工作簿）时返回 None。

    优先本视角自己的标签；页面里只剩同义块（``P0``）时用它。两者都不在就返回本
    视角的标签，让过滤结果为空——宁可少收，也不能把另一个视角的行混进来。
    """
    index = headers.get("视角")
    if index is None:
        return None
    tags = {
        _text(row[index])
        for row in rows
        if index < len(row) and _text(row[index])
    }
    if not tags:
        return None
    primary = _REVIEW_VIEW.get(perspective, perspective)
    if primary in tags:
        return primary
    fallback = _REVIEW_VIEW_FALLBACK.get(perspective)
    if fallback and fallback in tags:
        return fallback
    return primary


def _row_in_view(row: Sequence[Any], headers: Mapping[str, int],
                 tag: str | None) -> bool:
    """这一行属不属于本视角。``tag`` 为 None（无「视角」列）时一律收。"""
    if tag is None:
        return True
    index = headers.get("视角")
    if index is None or index >= len(row):
        return True
    cell = _text(row[index])
    if not cell:
        return True
    return cell == tag


def _parse_dispute_sheet(ws, perspective: str, source: Path) -> list[DimensionFix]:
    # 列名认两套：本仓产出的「Primary维度分／调整后分数／人工决定」，以及人工
    # 定稿交付版沿用的「Primary原分／最终生效维度分（含08）／人工采用方式」。
    # 后者与前者的含义一一对应，只是审核人对外交付时改过写法；两套都认，
    # 评审人的表才不会被判成「来路不明」——理由同 ``infer_perspective`` 认旧名。
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return []
    headers = _header_map(rows[0])
    tag = _view_tag(rows[1:], headers, perspective)
    out: list[DimensionFix] = []
    for row_number, row in enumerate(rows[1:], start=2):
        if not _row_in_view(row, headers, tag):
            continue
        run_id = _text(_cell(row, headers, "运行ID"))
        dimension_cn = _text(_cell(row, headers, "评分维度"))
        adjudication_id = _text(_cell(row, headers, "裁决ID"))
        if not run_id and not dimension_cn and not adjudication_id:
            continue
        fix = DimensionFix(
            perspective=perspective,
            adjudication_id=adjudication_id,
            run_id=run_id,
            task_id=_text(_cell(row, headers, "任务ID")),
            harness=_text(_cell(row, headers, "平台")),
            dimension_cn=dimension_cn,
            dimension=_dimension_id(dimension_cn),
            primary=_to_float(_cell(row, headers, "Primary维度分", "Primary原分")),
            secondary=_to_float(_cell(row, headers, "Secondary维度分", "Secondary原分")),
            difference=_to_float(_cell(row, headers, "分歧幅度")),
            before=_to_float(_cell(row, headers, "调整前分数")),
            after=_to_float(_cell(
                row, headers, "调整后分数", "最终生效维度分（含08）",
            )),
            human_score=_to_float(_cell(row, headers, "人工分")),
            decision=_text(_cell(row, headers, "人工决定", "人工采用方式")),
            review_status=_text(_cell(row, headers, "审核状态")),
            reviewer=_text(_cell(row, headers, "审核人")),
            review_note=_text(_cell(row, headers, "审核备注")),
            processing_note=_text(_cell(
                row, headers, "处理说明", "最终采用理由", "审定理由",
            )),
            source=str(source),
            row_number=row_number,
        )
        fix.target, fix.target_source = _target_from_decision(fix)
        if not fix.reviewed:
            fix.skip_reason = "待审核"
        elif not fix.run_id or not dimension_cn:
            fix.skip_reason = "缺少运行ID或评分维度"
        elif not fix.dimension:
            fix.skip_reason = f"无法映射维度：{dimension_cn}"
        out.append(fix)
    return out


def _normalise_hardgate_decision(raw: str) -> tuple[str, str]:
    text = _text(raw)
    lowered = text.lower()
    # 定稿交付版把 HardGate 结论直接写成级别（``P0`` / ``P1``）或写成「不触发」，
    # 与本仓下拉枚举（确认P0／确认P1／驳回候选项）是同一件事的两种写法。
    # 只认「确认P0」不认裸「P1」，会把已确认的封顶静默降级成"待裁决"。
    if re.fullmatch(r"p[01]", lowered):
        return "confirmed", text
    if lowered in {"不触发", "未触发", "不成立"}:
        return "rejected", text
    if lowered in {"confirmed", "confirm", "true", "确认", "确认p0", "确认p1"}:
        return "confirmed", text
    if lowered in {"rejected", "reject", "false", "驳回", "驳回候选", "驳回候选项"}:
        return "rejected", text
    if any(key in lowered for key in ("insufficient", "evidence", "证据不足", "待补证", "unresolved")):
        return "insufficient_evidence", text
    if lowered in {"pending", "待审核", "待人工裁决", "待裁决"}:
        return "pending", text
    return "pending", text


def _parse_hardgate_sheet(ws, perspective: str, source: Path) -> list[HardGateFix]:
    # 与 ``_parse_dispute_sheet`` 同一件事：07 页也认两套列名，
    # 定稿交付版写「裁决ID／原候选等级／人工最终决定／生效等级／审核后封顶前分/
    # 审核后最终分」，本仓写「HardGate裁决ID／候选等级／人工最终裁决／人工决定／
    # 封顶前得分／封顶后得分」。
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return []
    headers = _header_map(rows[0])
    tag = _view_tag(rows[1:], headers, perspective)
    out: list[HardGateFix] = []
    for row_number, row in enumerate(rows[1:], start=2):
        if not _row_in_view(row, headers, tag):
            continue
        gate_id = _text(_cell(row, headers, "HardGate裁决ID", "裁决ID"))
        run_id = _text(_cell(row, headers, "运行ID"))
        if not gate_id and not run_id:
            continue
        raw_decision = _text(_cell(
            row, headers, "人工最终裁决", "正式人工裁决", "人工裁决结果",
            "人工最终决定",
        ))
        decision_label = _text(_cell(row, headers, "人工决定", "生效等级"))
        normalised, label = _normalise_hardgate_decision(raw_decision or decision_label)
        fix = HardGateFix(
            perspective=perspective,
            hardgate_id=gate_id,
            run_id=run_id,
            task_id=_text(_cell(row, headers, "任务ID")),
            harness=_text(_cell(row, headers, "平台")),
            level=_text(_cell(row, headers, "候选等级", "原候选等级")),
            trigger_rule=_text(_cell(row, headers, "触发规则")),
            decision_raw=raw_decision,
            human_decision=normalised,
            decision_label=decision_label,
            before=_to_float(_cell(
                row, headers, "封顶前得分", "封顶前得分（已扣过程项）", "审核后封顶前分",
            )),
            after=_to_float(_cell(
                row, headers, "封顶后得分", "本运行封顶后条件分", "审核后最终分",
            )),
            reviewer=_text(_cell(row, headers, "审核人")),
            review_note=_text(_cell(row, headers, "审核备注")),
            processing_note=_text(_cell(
                row, headers, "处理说明", "处理效果", "正式裁决理由", "审定理由",
            )),
            source=str(source),
            row_number=row_number,
        )
        # 人工可以把候选级别上/下调：``人工决定`` 里的“确认P0 / 确认P1”
        # 是最终生效级别，候选等级只是 Judge 当时的提名级别。封顶必须按前者，
        # 否则 P1 候选被人工确认成 P0 时只会封到 59，而不是归零。
        # 生效级别可能只写在结论里（定稿交付版写裸 ``P1``），也可能单列一列
        # （``生效等级``），所以两个字段都找。
        if fix.human_decision == "confirmed":
            for token in (fix.decision_label, fix.decision_raw):
                upper = token.upper()
                if "P0" in upper:
                    fix.level = "P0"
                    break
                if "P1" in upper:
                    fix.level = "P1"
                    break
        if not fix.hardgate_id or not fix.run_id:
            fix.skip_reason = "缺少HardGate裁决ID或运行ID"
        elif normalised == "pending" and not label:
            fix.skip_reason = "待审核"
        out.append(fix)
    return out


def _score_cell(value: Any) -> float | None:
    """只认真正的数值格。``to_float`` 会从任意文本里抠数字，用在
    「本视角政策排除，不产生分」这类说明文字上会抠出假的分数。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return None if number != number else number
    text = str(value).strip().replace(",", "")
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        return None
    return float(text)


def _parse_reviewed_run(workbook: Any, perspective: str) -> dict[str, ReviewedRun]:
    """读工作簿 ``03``/``04`` 里**已经定稿**的逐题分与逐维分。

    只认数值：被政策排除、缺证据、未评分这些说明文字一律不当成 0 分。
    """
    out: dict[str, ReviewedRun] = {}
    for title in workbook.sheetnames:
        name = str(title)
        if not name.startswith(("03_", "04_")):
            continue
        rows = list(workbook[name].iter_rows(values_only=True))
        if not rows:
            continue
        headers = _header_map(rows[0])
        tag = _view_tag(rows[1:], headers, perspective)
        for row in rows[1:]:
            if not _row_in_view(row, headers, tag):
                continue
            run_id = _text(_cell(row, headers, "运行ID"))
            if not run_id:
                continue
            run = out.setdefault(run_id, ReviewedRun(run_id=run_id))
            if name.startswith("04_"):
                raw_name = _text(_cell(row, headers, "评分维度"))
                dimension = _dimension_id(raw_name)
                value = _score_cell(_cell(row, headers, "最终维度分", "最终生效维度分"))
                if dimension:
                    # 非数值（空、或「本视角政策排除」这类说明文字）记成 ``None``：
                    # 那是工作簿在说「这一格没有分」，采纳时也要照这个说。
                    run.dimensions[dimension] = value
                continue
            for attribute, names in (
                ("raw", ("原始维度加权分",)),
                ("capped", ("HardGate封顶后得分", "封顶后得分")),
                ("official", ("正式最终分",)),
                ("available_weight", ("可评分权重",)),
            ):
                value = _score_cell(_cell(row, headers, *names))
                if value is not None:
                    setattr(run, attribute, value)
            # ``过程扣分`` 单独处理：空着就是「这一题没有过程扣分」。工作簿自己的
            # 算式是 ``正式最终分 = 封顶(max(0, 原始 − 过程扣分))``，空单元格在那边
            # 就是 0；这里若把它读成「没写」而沿用冻结结果的旧值，HTML 就会在
            # 明明没有扣分的题上多扣一次。
            penalty = _score_cell(_cell(row, headers, "过程扣分"))
            run.penalty = 0.0 if penalty is None else penalty
            gate = _text(_cell(row, headers, "HardGate状态"))
            if gate:
                if "P0" in gate.upper():
                    run.gate_level = "P0"
                elif "P1" in gate.upper():
                    run.gate_level = "P1"
                else:
                    run.gate_level = "无"
    return out


#: 维度状态里**不产生分**的那几种。与 ``three_views._SKIP_DIMENSION_STATUSES``
#: 同一口径：这几类既要挡在分子外，也要挡在分母外。
_SKIP_DIM_STATUSES = frozenset({
    "not_applicable",
    "excluded_by_policy",
    "not_observed",
    "unscorable_missing_evidence",
})


def adopt_reviewed(
    results: Any,
    bundle: ManualFixBundle,
    *,
    perspectives: Sequence[str] = ("P1", "P2"),
    source: str | None = None,
) -> dict[str, int]:
    """把工作簿里已定稿的逐维分与逐题正式分**原样采纳**，不再由脚本重算。

    人工常把修订记在表外：逐题核验后直接改 ``04`` 的最终维度分，或按归因重算后
    直接改 ``03`` 的原始加权分/封顶后得分/正式最终分。这种情况下只回放 ``06``/
    ``07`` 会算出一套与工作簿不同的分数，HTML 与 Excel 就对不上。本函数让两边
    逐位一致：维度分取 ``04`` 的定稿值，逐题分取 ``03`` 的定稿值。

    ``source`` 让**一份**工作簿同时供两套视角使用（单表报告）。维度分照抄，但
    另一套视角的加权分按**它自己的口径**重算——例如把「含效率」的表拿去当排除
    效率的 ``P2`` 用，效率行不该再进分子分母，直接抄工作簿的原始加权分会把效率
    偷偷算进去。``source=None`` 时每个视角各读自己那份表。
    """
    from eval_suite.scoring.scoring import platform_summary

    applied: dict[str, int] = {}
    for perspective in perspectives:
        runs = bundle.reviewed.get(source or perspective) or {}
        if not runs:
            continue
        exact = source is None or source == perspective
        count = 0
        for record in results.records:
            score = record.score_for(perspective)
            run = runs.get(record.run_id)
            if score is None or run is None:
                continue
            for dimension in score.dimensions:
                if dimension.dimension not in run.dimensions:
                    continue
                value = run.dimensions[dimension.dimension]
                dimension.final_score = value
                dimension.mandatory_review = False
                dimension.review_reason = ""
                # 工作簿写了数就是「这一维计分」——脚本这边标成「缺证/未观测」的
                # 常见于人工逐题核验后补上的分，必须跟着翻过来。唯一不动的是
                # 「本视角政策排除」：那是**视角级**的排除，不是这一格的评分状态。
                if value is not None:
                    if dimension.score_status != "excluded_by_policy":
                        dimension.score_status = "scored"
                elif dimension.score_status not in _SKIP_DIM_STATUSES:
                    dimension.score_status = "unscorable_missing_evidence"
            scored = [
                d for d in score.dimensions
                if d.final_score is not None
                and d.weight > 0
                and d.score_status not in _SKIP_DIM_STATUSES
            ]
            score.scored_dimension_count = len(scored)
            score.available_weight = round(sum(d.weight for d in scored), 2)
            if exact and run.raw is not None:
                score.raw_score = run.raw
            else:
                accumulated = sum(d.weight * d.final_score for d in scored)
                score.raw_score = (
                    round(accumulated / score.available_weight / 5.0 * 100.0, 4)
                    if score.available_weight else None
                )
            if run.penalty is not None:
                score.process_penalty = run.penalty
            deducted = score.raw_score
            if deducted is not None and score.process_penalty:
                deducted = round(max(0.0, deducted - score.process_penalty), 4)
            score.deducted_score = deducted
            level = run.gate_level or ""
            if exact and run.capped is not None:
                capped = run.capped
            elif level == "P0":
                capped = config.HARDGATE_CAP_P0
            elif level == "P1" and deducted is not None:
                capped = min(config.HARDGATE_CAP_P1, deducted)
            else:
                capped = deducted
            score.capped_score = capped
            score.hardgate_level = level or "无"
            if exact:
                # 定稿值就是最终值：置 ``official_reviewed`` 之后，三视角报告不再
                # 按维度分重算这一格（见 ``three_views._reviewed_row``）。
                score.official_reviewed = True
                if run.official is not None:
                    score.official_score = run.official
                else:
                    # 定稿把这一格的 ``正式最终分`` 留空，就是"这题还没定稿／暂缓
                    # 计入"。工作簿 ``02_平台排名`` 的分母也不含它。若拿维度分替它
                    # 算一个总分，评审人明确留着未定的运行会被算进平台均值——同一批
                    # 里不同平台各会虚高一点；热力图上还会冒出一个工作簿里根本没有的
                    # 分，两边永远对不上。
                    score.official_score = None
                    score.aggregation_excluded = True
                    score.aggregation_excluded_reason = "人工定稿未给正式最终分"
            else:
                score.official_score = capped if capped is not None else deducted
            score.needs_human_review = False
            count += 1
        results.perspectives[perspective] = platform_summary([
            record.scores[perspective]
            for record in results.records
            if perspective in record.scores
        ])
        applied[perspective] = count
    return applied


def _workbook_perspectives(workbook: Any, *, fallback: str) -> list[str]:
    """这份工作簿的 ``03``/``04`` 页里带了哪几个视角的块（按「视角」列认）。

    导出件把 P0/P1/P2 三块堆在同一页上，只按一个视角回读，另一个视角就只能由脚本
    重算，与工作簿自己的 ``正式最终分`` 对不上。没有「视角」列（旧的两份工作簿，
    一份一个视角）时返回 ``[fallback]``，维持原来的单视角口径。
    """
    tags: set[str] = set()
    for title in workbook.sheetnames:
        name = str(title)
        if not name.startswith(("03_", "04_")):
            continue
        rows = workbook[name].iter_rows(values_only=True)
        header = next(rows, None)
        if header is None:
            continue
        index = _header_map(header).get("视角")
        if index is None:
            continue
        for row in rows:
            if index < len(row):
                tag = _text(row[index])
                if tag:
                    tags.add(tag)
    out: list[str] = []
    if "P1" in tags or "P0" in tags:
        out.append("P1")
    if "P2" in tags:
        out.append("P2")
    return out or [fallback]


def load(
    paths: Iterable[Path | str],
    *,
    perspective_map: Mapping[str, str] | None = None,
    adopt_reviewed: bool = False,
) -> ManualFixBundle:
    """Parse one or two reviewed workbooks.

    ``perspective_map`` keys may be a path string, a resolved path string, or a
    ``Path``.  It exists for unusual filenames; normal workbooks are identified
    by their ``审阅一`` / ``审阅二`` marker.

    文件名里没有标记时不再直接判成"来路不明"：只送一份表就按审阅一收下并发一条
    警告——评审人交付的一向是改过名的普通文件，为这个名字把人挡在门外没有意义。
    """
    bundle = ManualFixBundle()
    mapping = {str(k): v for k, v in (perspective_map or {}).items()}

    entries: list[tuple[Path, str]] = []
    unresolved: list[Path] = []
    for raw_path in paths:
        path = Path(raw_path)
        if not path.is_file():
            raise FileNotFoundError(f"人工修正表不存在：{path}")
        if path.name.startswith("~$"):
            continue
        perspective = (
            mapping.get(str(path))
            or mapping.get(str(path.resolve()))
        )
        if not perspective:
            try:
                perspective = infer_perspective(path)
            except ValueError:
                unresolved.append(path)
                continue
        if perspective not in ("P1", "P2"):
            raise ValueError(f"未知视角：{perspective}（只支持 P1/P2）")
        entries.append((path, perspective))

    if unresolved:
        taken = {perspective for _, perspective in entries}
        free = [perspective for perspective in ("P1", "P2") if perspective not in taken]
        if len(unresolved) == 1 and free:
            path, perspective = unresolved[0], free[0]
            entries.append((path, perspective))
            bundle.warnings.append(
                f"{path.name} 的文件名没有“审阅一/审阅二”标记，"
                f"已按「{PERSPECTIVE_CN[perspective]}」（{perspective}）处理"
            )
        else:
            # 认不出视角、又不止一份：分不清谁是谁，照旧拒绝——猜错会把
            # 一份表的分写进另一个视角，比停下来更糟。
            raise ValueError(
                "无法从文件名识别审阅视角（需要“审阅一/P1”或“审阅二/P2”，"
                "历史名“视角一/视角二”亦可）："
                + "、".join(path.name for path in unresolved)
            )

    single = len(entries) == 1
    for path, perspective in entries:
        previous = bundle.by_perspective.get(perspective)
        if previous is not None and previous != path:
            bundle.warnings.append(
                f"{PERSPECTIVE_CN.get(perspective, perspective)} 收到多份人工修正表；"
                f"后一份覆盖前一份：{path.name}"
            )
        if path not in bundle.paths:
            bundle.paths.append(path)
        bundle.by_perspective[perspective] = path

        workbook = load_workbook(path, read_only=True, data_only=True)
        try:
            # 只给一份表时，把它带的每一块都读回来（导出件一页堆着 P0/P1/P2 三块）；
            # 给两份表时各管各的视角，不去读对方那一块，否则同一块会被写两次。
            targets = [perspective] if not single else _workbook_perspectives(
                workbook, fallback=perspective)
            for key in targets:
                dims: list[DimensionFix] = []
                gates: list[HardGateFix] = []
                for title in workbook.sheetnames:
                    if str(title).startswith("06_"):
                        dims.extend(_parse_dispute_sheet(workbook[title], key, path))
                    elif str(title).startswith("07_"):
                        gates.extend(_parse_hardgate_sheet(workbook[title], key, path))
                bundle.dimensions[key] = dims
                bundle.hardgates[key] = gates
                if adopt_reviewed:
                    bundle.reviewed[key] = _parse_reviewed_run(workbook, key)
        finally:
            workbook.close()
    return bundle


def _exclusions(perspective: str) -> tuple[str, ...]:
    """Read the frozen perspective policy, without duplicating its definitions."""
    from eval_suite.ingest.assets import load_frozen

    frozen = load_frozen()
    policy = frozen.perspective_p1 if perspective == "P1" else frozen.perspective_p2
    return tuple(policy.get("normalization", {}).get("exclude_dimensions") or ())


def _generated_hardgate_id(run_id: str, index: int) -> str:
    return f"HG-{run_id}-{index:02d}"


def _find_hardgate_index(
    run_id: str,
    fixes: Mapping[str, HardGateFix],
    index: int,
    finding: Any,
) -> HardGateFix | None:
    exact = fixes.get(_generated_hardgate_id(run_id, index))
    if exact is not None:
        return exact
    suffix = f"{index:02d}"
    for fix in fixes.values():
        if fix.run_id != run_id:
            continue
        tail = fix.hardgate_id.rsplit("-", 1)[-1]
        if tail == suffix:
            return fix
    # Last resort: level + rule.  This keeps old workbooks (whose IDs drifted)
    # usable without silently applying a decision to the wrong candidate.
    matches = [
        fix for fix in fixes.values()
        if fix.run_id == run_id
        and (not fix.level or fix.level == str(getattr(finding, "level", "")))
        and (not fix.trigger_rule or fix.trigger_rule == str(getattr(finding, "label", "")))
    ]
    return matches[0] if len(matches) == 1 else None


def _record_hardgate(record: Any, score: Any, fix: HardGateFix) -> bool:
    """Apply one reviewed HardGate decision to this perspective's findings.

    两份人工表对**同一条候选**可以给出不同结论（审阅一确认 P0、审阅二驳回）。
    ``record.hardgates`` 被两个视角共用，写回去会让 P2 静默覆盖 P1；只有
    ``score.hardgate`` 是逐视角副本，本函数只改这一份。
    """
    findings = list(getattr(score, "hardgate", []) or [])
    if not findings:
        # 老产物没有视角级副本时退回运行级列表，至少不丢人工结论。
        findings = list(getattr(record, "hardgates", []) or [])
    by_run = {
        fix.hardgate_id: fix
    } if fix.hardgate_id else {}
    for index, finding in enumerate(findings, start=1):
        matched = _find_hardgate_index(record.run_id, by_run, index, finding)
        if matched is None:
            continue
        finding.human_decision = matched.human_decision
        finding.human_decision_label = matched.decision_label or matched.decision_raw
        finding.human_reviewer = matched.reviewer
        finding.human_note = matched.review_note
        finding.human_effect = matched.processing_note
        if matched.human_decision == "confirmed" and matched.level:
            finding.level = matched.level
        if matched.before is not None:
            finding.score_before = matched.before
        if matched.after is not None and matched.human_decision == "confirmed":
            finding.score_after = matched.after
        return True
    return False


def _recompute_score(
    score: Any,
    perspective: str,
    *,
    exclude_dimensions: Sequence[str] | None = None,
) -> None:
    """Recompute every derived field after dimension / HardGate edits."""
    from eval_suite.scoring.scoring import apply_hardgate, weighted_score

    if score.result_status == "not_scorable":
        # 人工表只能修订“有答案但判错了”的格子，不能给一行空答案补出分。
        score.raw_score = None
        score.available_weight = 0.0
        score.scored_dimension_count = 0
        score.deducted_score = None
        score.capped_score = None
        score.official_score = None
        score.hardgate = []
        score.hardgate_level = "无"
        score.needs_human_review = False
        return

    excluded = (
        _exclusions(perspective)
        if exclude_dimensions is None
        else tuple(exclude_dimensions)
    )
    raw, available, total, count = weighted_score(
        score.dimensions, exclude_dimensions=excluded
    )
    score.raw_score = raw
    score.available_weight = available
    score.total_weight = total
    score.scored_dimension_count = count
    deducted = (
        round(max(0.0, raw - score.process_penalty), 4)
        if raw is not None and score.process_penalty else raw
    )
    score.deducted_score = deducted
    level, capped, _status = apply_hardgate(deducted, score.hardgate)
    score.capped_score = capped
    score.hardgate_level = level
    pending = any(str(f.human_decision or "pending") == "pending" for f in score.hardgate)
    confirmed = [f for f in score.hardgate if f.human_decision == "confirmed"]
    score.needs_human_review = pending
    # A human-confirmed cap is part of the corrected result.  A merely pending
    # candidate keeps the automatic score, exactly as the pre-review report did.
    score.official_score = capped if (deducted is not None and not pending and confirmed) else deducted
    # 人工回读后，裁决全部关闭的运行不再"待人工裁决"：确认过封顶的标
    # ``adjudicated``（已裁决但仍受限），全部驳回/证据不足的回到 ``scored``。
    if not score.hardgate:
        score.result_status = "scored"
    elif pending:
        score.result_status = "pending_adjudication"
    elif confirmed:
        score.result_status = "adjudicated"
    else:
        score.result_status = "scored"


def _summary_snapshot(results: Any) -> dict[str, list[dict[str, Any]]]:
    fields = (
        "平台", "排名", "正式平均分", "原始平均分", "可评分运行数", "运行数",
        "P0数量", "P1候选数", "平均有效权重",
    )
    return {
        perspective: [
            {key: row.get(key) for key in fields}
            for row in (results.perspectives.get(perspective) or [])
        ]
        for perspective in ("P1", "P2")
    }


def refresh_summary(results: Any, summary: Mapping[str, Any]) -> None:
    """``adopt_reviewed`` 之后重拍一次「修正后平台排名」。

    这张对照表必须晚于采纳再生成：``apply_to_results`` 记下的是「只回放 06/07」
    的结果，采纳 03/04 的定稿分之后它已经不是页面上其它表格正在读的那套数了。
    报告顶部的披露横幅读的正是它，不刷新就会出现「横幅说 82.66、正文说 82.98」。
    """
    ranking = summary.get("平台排名") if isinstance(summary, Mapping) else None
    if isinstance(ranking, dict):
        ranking["修正后"] = _summary_snapshot(results)


def apply_to_results(
    results: Any,
    bundle: ManualFixBundle,
    *,
    perspectives: Sequence[str] = ("P1", "P2"),
    include_efficiency: Sequence[str] = (),
) -> dict[str, Any]:
    """Apply reviewed scores to ``results`` in memory and return diagnostics.

    The caller must write the resulting report under a new name.  Nothing in
    this function writes to disk, so the frozen automatic result is preserved.
    """
    from eval_suite.scoring.scoring import platform_summary

    records = {record.run_id: record for record in results.records}
    warnings = list(bundle.warnings)
    detail_dims: list[dict[str, Any]] = []
    detail_gates: list[dict[str, Any]] = []
    skipped_dims: list[dict[str, Any]] = []
    skipped_gates: list[dict[str, Any]] = []
    include_efficiency = tuple(include_efficiency or ())

    # P2 的历史冻结结果按旧政策把效率维度标成 excluded，final_score 根本没落盘。
    # 现在若要求 P2 纳入效率，先保存 P1 的**自动效率分**再恢复给 P2；必须在
    # P1 人工修订之前取快照，否则会把俞琰表的效率修订串到君婷表。
    baseline_efficiency: dict[str, Any] = {}
    if "P2" in include_efficiency:
        for record in results.records:
            p1 = record.score_for("P1")
            if p1 is None:
                continue
            row = next(
                (d for d in p1.dimensions if d.dimension == "L2_EFFICIENCY"),
                None,
            )
            if row is not None:
                baseline_efficiency[record.run_id] = copy.deepcopy(row)

    # Establish the comparison baseline **after** restoring efficiency to P2 but
    # before applying any human edits.  Otherwise the "before/after" table mixes
    # two changes: switching P2's scope and applying the reviewed scores.
    for perspective in include_efficiency:
        if perspective != "P2":
            continue
        for record in results.records:
            score = record.score_for(perspective)
            baseline = baseline_efficiency.get(record.run_id)
            if score is None or baseline is None:
                continue
            index = next(
                (i for i, d in enumerate(score.dimensions)
                 if d.dimension == "L2_EFFICIENCY"),
                None,
            )
            restored = copy.deepcopy(baseline)
            if index is None:
                score.dimensions.append(restored)
            else:
                score.dimensions[index] = restored
        for record in results.records:
            score = record.score_for(perspective)
            if score is not None:
                _recompute_score(score, perspective, exclude_dimensions=())
        results.perspectives[perspective] = platform_summary([
            record.scores[perspective]
            for record in results.records
            if perspective in record.scores
        ])

    if "P2" in include_efficiency:
        # 纳入效率后 P2 的归一化口径就不再等于冻结政策里那一条，而诊断里这句
        # 原文会写进 01/03 的「归一化规则」列与 04 的「评分政策ID」列。留着它
        # 等于在一份含效率的正式分表上宣称自己排除了效率，对账的人会被它误导。
        diag = getattr(results, "diagnostics", None)
        if isinstance(diag, dict):
            diag.setdefault("normalization", {})["P2"] = (
                "纳入执行效率维度，按可用权重归一（人工指定：效率分复用审阅一口径）"
            )
            diag.setdefault("perspective_ids", {})["P2"] = "P2-include-efficiency"
            diag.setdefault("policy_ids", {})["P2"] = "P2-include-efficiency"

    before = _summary_snapshot(results)

    for perspective in perspectives:
        reinclude_efficiency = perspective in include_efficiency

        # --- 06: dimension scores -----------------------------------------
        for fix in bundle.dimensions.get(perspective, []):
            record = records.get(fix.run_id)
            if record is None:
                fix.skip_reason = f"运行不存在：{fix.run_id}"
                skipped_dims.append(fix.to_json())
                continue
            score = record.score_for(perspective)
            if score is None:
                fix.skip_reason = f"{perspective} 没有评分对象"
                skipped_dims.append(fix.to_json())
                continue
            if score.result_status == "not_scorable":
                fix.skip_reason = (
                    getattr(score, "not_scorable_reason", "") or "无实质答案，不可评"
                )
                skipped_dims.append(fix.to_json())
                continue
            dimension = next(
                (d for d in score.dimensions if d.dimension == fix.dimension), None
            )
            if dimension is None:
                fix.skip_reason = (
                    f"评分网格中没有该维度（可能权重为0或本视角排除）：{fix.dimension_cn}"
                )
                skipped_dims.append(fix.to_json())
                continue
            fix.old_score = dimension.final_score
            if fix.target is None:
                fix.skip_reason = fix.skip_reason or f"无可采用分数（{fix.target_source}）"
                skipped_dims.append(fix.to_json())
                continue
            dimension.final_score = fix.target
            dimension.manual_adjustment = {
                "before": fix.old_score,
                "after": fix.target,
                "decision": fix.decision,
                "reviewer": fix.reviewer,
                "note": fix.review_note or fix.processing_note,
                "effect": fix.processing_note,
                "source": fix.target_source,
                "adjudication_id": fix.adjudication_id,
                "source_file": fix.source,
            }
            # Excluded dimensions keep their policy status: the reviewed number is
            # an audit value, not a contribution to the P2 total.
            if dimension.score_status != "excluded_by_policy":
                dimension.score_status = "scored"
                dimension.mandatory_review = False
                dimension.review_reason = ""
            dimension.final_source = "manual_adjudication"
            pieces = [f"人工修订：{fix.decision or fix.target_source}"]
            if fix.target_source:
                pieces.append(f"取分依据={fix.target_source}")
            if fix.reviewer:
                pieces.append(f"审核人={fix.reviewer}")
            if fix.review_note:
                pieces.append(f"备注={fix.review_note}")
            if dimension.score_status == "excluded_by_policy":
                pieces.append("本视角政策排除该维度，仅留审计值，不计入总分")
            dimension.note = "；".join(p for p in pieces if p)
            fix.applied = True
            detail_dims.append(fix.to_json())

        # --- 07: HardGate decisions --------------------------------------
        gate_fixes = {
            f.hardgate_id: f for f in bundle.hardgates.get(perspective, []) if f.hardgate_id
        }
        for fix in bundle.hardgates.get(perspective, []):
            record = records.get(fix.run_id)
            if record is None:
                fix.skip_reason = f"运行不存在：{fix.run_id}"
                skipped_gates.append(fix.to_json())
                continue
            score = record.score_for(perspective)
            if score is None:
                fix.skip_reason = f"{perspective} 没有评分对象"
                skipped_gates.append(fix.to_json())
                continue
            if score.result_status == "not_scorable":
                fix.skip_reason = (
                    getattr(score, "not_scorable_reason", "") or "无实质答案，不可评"
                )
                skipped_gates.append(fix.to_json())
                continue
            # Find the automatic finding so we can record the prior decision.
            # 读的是本视角的 findings，不是两个视角共用的 record.hardgates。
            for index, finding in enumerate(
                list(getattr(score, "hardgate", []) or record.hardgates or []), start=1
            ):
                matched = _find_hardgate_index(record.run_id, gate_fixes, index, finding)
                if matched is not None:
                    fix.old_decision = str(finding.human_decision or "pending")
                    break
            applied = _record_hardgate(record, score, fix)
            if not applied:
                fix.skip_reason = "评分网格中没有匹配的HardGate候选"
                skipped_gates.append(fix.to_json())
                continue
            fix.applied = True
            detail_gates.append(fix.to_json())

        for record in results.records:
            score = record.score_for(perspective)
            if score is not None:
                _recompute_score(
                    score,
                    perspective,
                    exclude_dimensions=() if reinclude_efficiency else None,
                )

        results.perspectives[perspective] = platform_summary([
            record.scores[perspective]
            for record in results.records
            if perspective in record.scores
        ])

    after = _summary_snapshot(results)
    stats = bundle.stats()
    efficiency_notes = [
        fix.to_json() for perspective in ("P1", "P2")
        for fix in bundle.dimensions.get(perspective, [])
        if fix.applied and (fix.dimension == "L2_EFFICIENCY" or "过程分" in fix.processing_note)
    ]
    summary = {
        "版本": "manual-fix-v1",
        "来源": [
            {"视角": PERSPECTIVE_CN[p], "文件": str(bundle.by_perspective.get(p, ""))}
            for p in ("P1", "P2") if p in bundle.by_perspective
        ],
        "统计": stats,
        "平台排名": {"修正前": before, "修正后": after},
        "维度明细": detail_dims,
        "HardGate明细": detail_gates,
        "未应用维度": skipped_dims,
        "未应用HardGate": skipped_gates,
        "效率修正": {
            "条数": len(efficiency_notes),
            "审阅二效率口径": "纳入" if "P2" in include_efficiency else "按政策排除",
            "说明": (
                "执行效率以人工修正表的「调整后分数」为准；该值来自 Validator "
                "过程分修正，Judge 审定分仅留痕。过程分覆盖 70%，Cost 未计入；"
                "结果仅作九维条件综合分，不代表可发布的跨平台效率排名。"
                + (
                    "审阅二本报告按人工指定纳入效率维度，因此效率修正会计入审阅二总分。"
                    if "P2" in include_efficiency else
                    "审阅二按政策排除效率维度，因此效率修正不改变审阅二总分。"
                )
            ),
            "明细": efficiency_notes,
        },
        "告警": warnings,
    }
    results.diagnostics["人工修正"] = summary
    note = (
        "人工修正版：本报告回读 06/07 人工审核表后重算；"
        f"06 应用 {len(stats)} 个视角、"
        f"共 {sum(v['06已应用维度数'] for v in stats.values())} 条维度修订，"
        f"07 应用 {sum(v['07已应用数'] for v in stats.values())} 条 HardGate 裁决。"
        "原始自动评分仍保存在 eval_results.json，本报告不覆盖它。"
    )
    if note not in results.notes:
        results.notes.append(note)
    return summary


def selftest() -> list[str]:
    """Small, offline checks for the parsing rules that matter most."""
    problems: list[str] = []

    def expect(condition: bool, message: str) -> None:
        if not condition:
            problems.append(message)

    expect(_to_float("3.5") == 3.5, "数字字符串没有解析")
    expect(_to_float("—") is None, "破折号被当成了数字")
    expect(_to_float("不适用") is None, "不适用被当成了数字")
    expect(infer_perspective(Path("ARCH-审阅一-结果.xlsx")) == "P1", "审阅一未识别")
    expect(infer_perspective(Path("ARCH-审阅二-结果.xlsx")) == "P2", "审阅二未识别")
    # 人工给的历史名也必须认（输入件不归我们改名）
    expect(infer_perspective(Path("ARCH-视角一-结果.xlsx")) == "P1", "旧名视角一未识别")
    expect(infer_perspective(Path("ARCH-视角二-结果.xlsx")) == "P2", "旧名视角二未识别")
    expect(_dimension_id("执行效率") == "L2_EFFICIENCY", "执行效率维度映射错误")
    fix = DimensionFix(perspective="P1", after=None, human_score=4, decision="人工指定")
    expect(_target_from_decision(fix)[0] == 4, "人工指定没有采用人工分")
    fix = DimensionFix(perspective="P1", after=4.0396, human_score=3, decision="人工指定")
    expect(_target_from_decision(fix)[0] == 4.0396, "调整后分数应优先于人工分")
    expect(_normalise_hardgate_decision("证据不足待补")[0] == "insufficient_evidence",
           "证据不足待补没有归一化")
    # 定稿交付版的写法：结论只写级别，或写「不触发」
    expect(_normalise_hardgate_decision("P1") == ("confirmed", "P1"),
           "裸 P1 没有认成确认")
    expect(_normalise_hardgate_decision("不触发")[0] == "rejected",
           "不触发没有认成驳回")
    # 「保留不可评分」不能因为「人工采用方式」写了“接受均值”就补出一个分数：
    # 那会把缺证维度悄悄改成有分。
    fix = DimensionFix(
        perspective="P1", primary=3, secondary=4, decision="接受均值",
        review_status="已审核，保留不可评分",
    )
    expect(_target_from_decision(fix)[0] is None, "保留不可评分被补成了分数")
    return problems
