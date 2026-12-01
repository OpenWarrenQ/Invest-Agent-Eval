"""Layer 3A 评分前准入的**执行引擎**（方案 §8）。

合同面全在 ``layers``：26 条准入规则、21 组逐维证据、四层状态聚合函数与状态词典。
本模块只做"把真实批次资产喂进这些规则、算出结论、落盘"，不含任何口径定义——
改规则请改 ``layers``，改读法请改这里。

分工：

``AdmissionContext``
    一次性读入批次资产（归一化 runlog、编译资产、冻结基座、跑批 trace），只读。
``evaluate_batch``
    逐条执行 ``layers.ADMISSION_RULES``，产出 ``CheckRecord``（严格对齐
    ``layers.CHECK_RECORD_FIELDS`` 十三字段）与逐 run×metric 的 ``EvidenceVerdict``。
``AdmissionReport``
    聚合到运行层与批次层，落盘 JSON / JSONL / CSV。

**三条读数据时不许忘的纪律**（全部有实测依据，见各规则实现处的注释）：

1. 数据源没有的字段记 ``UNKNOWN``，**不得**因为"数组非空"就判 ``PASS``。
   典型：runlog 的 ``events[]`` 里没有 ``event_id``/``parent_id``/``tool_call_id``，
   所以 ``PATH-TRACE`` 只能 ``UNKNOWN``——事件数组存在不等于链可关联。
2. ``HOLD``/``N/A``/``UNKNOWN`` 都不等于 Agent 失败，也不等于 0。
   报告措辞与聚合一律走 ``layers`` 的状态词典。
3. 适用性看**测前合同**，不看答案好坏。本批 12 题 ``multi_turn`` 全 ``not_applicable``，
   所以 ``L1_MULTITURN`` 恒为 ``N/A``——这是"测前不适用"，不是"缺证据"。
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from eval_suite.core import config
from eval_suite.core import layers as L
from eval_suite.core.layout_names import batch_dir

#: 本模块产出的报告格式版本。与 runlog 的 ``schema_version`` 不是一回事。
ADMISSION_SCHEMA_VERSION = "harness-layer3a/1.0.0"

#: 检查记录里 ``observed_value`` 的最大长度，避免把整份 runlog 塞进表格。
_OBSERVED_LIMIT = 600


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------

def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().upper()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def _clip(text: Any, limit: int = _OBSERVED_LIMIT) -> str:
    s = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False, default=str)
    s = s.replace("\n", " ").strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _norm_model(name: Any) -> str:
    """归一化模型名。

    实测：``telemetry.model`` 同时出现 ``DeepSeek-V4.1-Flash``（12 次）、
    ``deepseek-v4.1-flash``（24 次）与带地区后缀的 ``deepseek-v4.1-flash-huoshan``，
    都是同一个模型。比较前必须归一，否则 ``EFF-COMP`` 会把同一模型说成不可比。
    """
    return config.canonical_model(name)


def _parse_ts(value: Any) -> datetime | None:
    """解析 ``telemetry``/``Gold`` 里的时间。

    实测两套写法并存：``"2026-09-15 14:23:44"``（本地无时区）与
    ``"2026-09-15T14:23:44+08:00"``（ISO 带时区）。统一解析后再比大小。
    """
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    for fmt in (None, "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.fromisoformat(s) if fmt is None else datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _rel(path: Path, base: Path | None) -> str:
    if base is None:
        return str(path)
    try:
        return str(path.relative_to(base))
    except ValueError:
        return str(path)


# --------------------------------------------------------------------------
# 运行时收窄的受影响维度
# --------------------------------------------------------------------------

def narrow_affected(
    metrics: Iterable[str], *, active_metrics: Sequence[str] | None = None
) -> tuple[str, ...]:
    """把静态展开的受影响维度收窄到**本题真正启用**的那些。

    ``layers.expand_affected`` 是静态展开：``ALL`` 一律摊成九维。规则表里的
    ``按影响``/``按题``/``当前metric`` 更是刻意统一落到 ``ALL``，等引擎在运行时
    收窄（见 ``layers.METRIC_ALIASES`` 的注释与 ``layers`` 模块顶部硬约束）。
    收窄依据只有一处：``bundle_index.json`` 的 ``weights``——权重为 0 的维度本题
    不启用，不该被一条属于别的维度的规则拖下水。
    """
    if active_metrics is None:
        return tuple(m for m in metrics if m in L.METRIC_INDEX)
    active = set(active_metrics)
    ordered = [m for m in L.DIMENSIONS if m in active and m in set(metrics)]
    return tuple(ordered)


def expand_affected_for_run(
    rule: L.AdmissionRule, ctx: "AdmissionContext", run: Mapping[str, Any] | None
) -> tuple[str, ...]:
    """``admission.expand_affected``：规则的受影响维度在某个 run 上的实际范围。"""
    static = rule.affected_metrics()
    if run is None:
        return static
    return narrow_affected(static, active_metrics=ctx.active_metrics(run.get("task_id")))


def expand_affected_for_task(
    rule: L.AdmissionRule, ctx: "AdmissionContext", task_id: str
) -> tuple[str, ...]:
    """规则的受影响维度在某个题上的实际范围（题级规则用）。"""
    return narrow_affected(rule.affected_metrics(), active_metrics=ctx.active_metrics(task_id))


#: 规则结论落到**证据组**上的方式。刻意手写而不是从 ``score_action`` 推导：
#: 每一条都要能说清"为什么这条规则的失败会按住这几个维度"。
#:
#: - ``block``  → 给受影响维度的关键证据组打 ``BLOCKED``（合同/资产本身不成立）
#: - ``hold``   → 打 ``FAIL``，维度层由 ``layers.aggregate_metric`` 落成 ``HOLD``
#: - ``none``   → 不落维度，只进检查记录（诊断类）
_RULE_IMPACT: dict[str, str] = {
    # G-A1：批次级。孤儿/临时文件按住受影响维度（本批无此文件）；引用不可解析属资产不成立。
    "A1-003": "hold",
    "A1-004": "block",
    # G-A2：单包完整性。
    "A2-002": "hold",   # 答案哈希链 —— HOLD_L1
    "A2-003": "hold",   # 截断 —— 只按住显式列出的五个 L1 维度
    "A2-004": "hold",   # 运行终态 —— 按题
    "A2-005": "hold",   # 附件实体
    "A2-006": "hold",   # Trace 事件链
    "A2-007": "hold",   # 计量值
    "A2-008": "hold",   # Gold Schema
    # G-A3：跨包一致性。
    "A3-001": "block",
    "A3-002": "hold",
    "A3-003": "block",
    "A3-004": "hold",
    "A3-005": "hold",
    # G-A4：语义与业务合同。合同缺陷 = 该题这些维度不成立。
    "A4-001": "block",
    "A4-002": "block",
    "A4-003": "hold",
    "A4-004": "none",   # Planning 是诊断项，不是九维（方案 §12.5）
    "A4-005": "hold",
    # G-A5：由证据组裁定派生，不再二次打标。
    # A5-002 的"claim-evidence 链缺失"已由 EVI-LINK 组记 UNKNOWN→HOLD；
    # A5-003 的"候选不可比"只限制**比较**，不否定该 run 的绝对分。
    # 两条都不落维度状态，否则会把同一件事算两遍。
    "A5-001": "none",
    "A5-002": "none",
    "A5-003": "none",
    "A5-004": "none",
}

#: 当合同要求的字段没有数据源时，**实际能拿到的最接近的东西**。
#: 只写进 ``detail`` 供修复定位，**不改变裁定**——方案 §8.3 步骤 3 说得很清楚：
#: 只有合同预先定义的等价证据才能替代，普通描述不能替代原始记录。
_SUBSTITUTE: dict[str, dict[str, str]] = {
    "CORR-ANSWER": {"answer_hash": "runlog.final_output.reply 现算 sha256（可复算但非采集时快照）",
                    "truncated": "reply 长度 + 原始 trace 字节数（只能提示，不能证明未截断）"},
    "CORR-GOLD": {"claim_id": "gold_snapshot.facts 的键（自由 dict，非 claim 结构）",
                  "status": "gold_snapshot.freeze_assessment（整包级，非逐事实）"},
    # 2026-10-15 改：此前 COV-REQ 的三个字段只能拿 ``must`` 的下标和语义凑，
    # 那是"指得到"不是"有 ID"。§9.2 展开落盘后这四个字段都有了真实来源，
    # 所以替代线索只在**展开结果自己缺字段**时才出现（如个别要求没绑上关键词组）。
    "COV-REQ": {"requirement_id": "同题其余要求的 requirement_id（缺的只是个别条目）",
                "importance": "同题其余要求的 importance",
                "acceptance_rule": "同题其余要求的 acceptance_rule"},
    "EVI-CLAIMS": {"claim_id": "答案里的 data-refId 锚点（指向工具调用，非 claim）",
                   "answer_span": "答案正文（无 span 偏移）"},
    "EVI-SOURCES": {"evidence_id": "gold_calibration_rc6.evidence_cards 的 relative_path+sha256（可定位，无稳定 ID）"},
    "EVI-LINK": {"claim_id": "无", "support_status": "无（链接可解析 ≠ 来源支持主张）"},
    "RES-ANSWER": {"validated_facts": "答案中的数值（未标注是否已核）",
                   "limitations": "答案中『限制/缺口/未能』类措辞（靠正则，非结构化字段）"},
    "DEL-CONTRACT": {"schema": "identity.deliverable_type（交付类型，非 schema）",
                     "delivery_channel": "无（runlog 不记交付渠道）"},
    "DEL-FILE": {"artifact_id": "declared_path 的文件名（可定位，非稳定 ID）",
                 "sha256": "现算磁盘文件 sha256（可复算但非回采时快照）",
                 "content_ref": "resolved_path（路径即内容引用）"},
    "MULTI-THREAD": {"turn_id": "runlog.approvals（本批全空）", "role": "无",
                     "effective_requirements": "task_contract.must（非逐轮生效要求）"},
    "PATH-CONTRACT": {"checkpoint_id": "无", "outcome": "contract.task_specs[tid].rules.FUNCTIONAL_PATH.expected_mode",
                      "evidence_rule": "rules.FUNCTIONAL_PATH 的 evaluator 字段", "dependencies": "无"},
    "PATH-TRACE": {"event_id": "tool_calls[].seq（序号，非全局唯一 ID）",
                   "parent_id": "无", "tool_call_id": "tool_calls[].seq+name（可用但不保证唯一）"},
    "PATH-PLAN": {"timestamps": "telemetry.started_at/ended_at（run 级，非步骤级）"},
    "REC-EVENT": {"error_id": "runlog.errors 的下标（字符串数组，无 ID）"},
    "REC-DISCLOSE": {"error_id": "无", "disclosure_status": "答案措辞正则（非结构化字段）"},
    "EFF-COMP": {"provider": "harness 名（非真实 provider）", "tools": "全批 tool_calls 的 name 并集",
                 "concurrency": "无", "quality_floor": "无（预算只有 latency/tool_calls/tokens/retries）"},
    "EFF-METRICS": {"cost": "无（无价表可算）", "wait": "无（无等待时间记录）"},
}

#: 打标时用的记号 → ``layers`` 状态词典里的值。``hold`` 打成 ``FAIL``，
#: 因为 ``aggregate_metric`` 把 ``FAIL``/``UNKNOWN`` 归到 ``HOLD``，而 ``BLOCKED`` 要原样透传。
_IMPACT_MARK = {"block": "BLOCKED", "hold": "FAIL"}


# --------------------------------------------------------------------------
# 上下文
# --------------------------------------------------------------------------

@dataclass
class AdmissionContext:
    """一个批次的只读准入输入。

    ``batch_root`` 就是 ``eval_out/<ts>/``。目录名沿用现有六个一级 ASCII
    目录，**不新增目录**——目录布局是交付契约，改名必须同步迁移读取方。
    """

    batch_id: str
    batch_root: Path
    asset_root: Path
    runlogs: list[dict[str, Any]]
    bundle_index: dict[str, dict[str, Any]] = field(default_factory=dict)
    contract: dict[str, Any] = field(default_factory=dict)
    batch_report: dict[str, Any] | None = None
    efficiency_budgets: dict[str, dict[str, Any]] = field(default_factory=dict)
    fallback_root: Path | None = None
    notes: list[str] = field(default_factory=list)

    # ---- 目录 ----
    @property
    def compile_dir(self) -> Path:
        return batch_dir(self.batch_root, "03_compiled_assets")

    @property
    def traces_dir(self) -> Path:
        return batch_dir(self.batch_root, "01_traces")

    @property
    def eval_dir(self) -> Path:
        return batch_dir(self.batch_root, "05_evaluation")

    @property
    def artifacts_dir(self) -> Path:
        return batch_dir(self.batch_root, "02_artifacts")

    @classmethod
    def from_layout(cls, layout: Any, **kw: Any) -> "AdmissionContext":
        """从 ``pipeline.Layout`` 建上下文。

        只用属性、不 import ``pipeline``——那会把 llm/judge 一串重依赖拖进来，
        而且 ``pipeline`` 之后要 import 本模块，会造成循环。
        """
        return cls(
            batch_id=getattr(layout, "batch_id", "") or layout.root.name,
            batch_root=Path(layout.root),
            asset_root=Path(layout.compile_dir) / "asset_root",
            runlogs=[],
            **kw,
        )

    # ---- 派生查询 ----
    def runs(self, task_id: str | None = None, harness: str | None = None) -> list[dict[str, Any]]:
        out = self.runlogs
        if task_id is not None:
            out = [r for r in out if r.get("task_id") == task_id]
        if harness is not None:
            out = [r for r in out if r.get("harness") == harness]
        return out

    def task_ids(self) -> list[str]:
        seen: list[str] = []
        for r in self.runlogs:
            tid = str(r.get("task_id") or "")
            if tid and tid not in seen:
                seen.append(tid)
        return sorted(seen)

    def bundle(self, task_id: str) -> dict[str, Any]:
        return self.bundle_index.get(str(task_id), {})

    def active_metrics(self, task_id: Any) -> tuple[str, ...]:
        """本题**测前启用**的九维。

        唯一取数处是 ``bundle_index.json`` 的 ``weights``。刻意不用
        ``task.json.protocol_dimension_weights``，也不用
        ``judge_rubric.dimensions[].weights``——那两处各有 AB/PB/ARCH 三套，
        本题跑的是 ARCH 匿名协议，混用会把适用性搞错。

        键名**两种写法都要认**。磁盘约定原本是英文短名（``multi_turn``），
        但 ``compile_rubrics.write_bundles`` 直接把内存口径的
        ``TaskBundle.weights``（``L1_*``/``L2_*``）写进了同一个文件，于是同一批
        编译产物换了键名。这里若按单一写法取数，取不到就是**静默的零权重**——
        权重全 0 → 九维一条都不启用 → 证据裁定数变成 0，而裁定数 0 从结论上看
        和"这批没什么可查的"长得一模一样。所以统一走 ``L.to_metric_id`` 翻译，
        翻不出来就丢弃（那就是真的不是九维）。
        """
        weights = self.bundle(str(task_id)).get("weights") or {}
        enabled: set[str] = set()
        for name, value in weights.items():
            metric_id = L.to_metric_id(name)
            if metric_id and float(value or 0) > 0:
                enabled.add(metric_id)
        return tuple(m for m in L.DIMENSIONS if m in enabled)

    def ownership(self, task_id: Any) -> dict[str, str]:
        """``metric_id -> ownership``。两种键名写法都认（同 :meth:`active_metrics`）。"""
        raw = self.bundle(str(task_id)).get("ownership") or {}
        out: dict[str, str] = {}
        for name, mode in raw.items():
            mid = L.to_metric_id(name)
            if mid:
                out[mid] = str(mode)
        return out

    def asset_file(self, task_id: Any, name: str) -> Path:
        return self.asset_root / "assets" / str(task_id) / name

    def load_asset(self, task_id: Any, name: str) -> dict[str, Any] | None:
        for cand in (
            self.asset_file(task_id, name),
            *([self.fallback_root / "assets" / str(task_id) / name] if self.fallback_root else []),
        ):
            if cand.exists():
                try:
                    return json.loads(cand.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    return None
        return None


def load_context(
    batch_root: Path | str,
    *,
    batch_id: str | None = None,
    fallback_root: Path | None = None,
) -> AdmissionContext:
    """读入一个批次的准入输入。

    输入清单（全部实测存在）::

        04_runlogs/runlogs.jsonl        36 行，schema_version=harness-runlog/2.2.1
        03_compiled_assets/contract.json            评分合同，task_specs[tid] 只有 rules 一个键
        03_compiled_assets/bundle_index.json        适用性/权重/归属的唯一取数处
        03_compiled_assets/efficiency_budgets/      逐题效率预算
        01_traces/batch_report.json       派发与 runner 记录（可选）
        01_traces/{harness}_runs/    原始 trace，只作证据引用不解析
    """
    from eval_suite.ingest.runlog import read_runlogs

    root = Path(batch_root)
    compile_dir = batch_dir(root, "03_compiled_assets")
    ctx = AdmissionContext(
        batch_id=batch_id or root.name,
        batch_root=root,
        asset_root=compile_dir / "asset_root",
        runlogs=[],
        fallback_root=fallback_root if fallback_root is not None else config.FROZEN_BASELINE,
    )

    runlog_path = batch_dir(root, "04_runlogs") / "runlogs.jsonl"
    if runlog_path.exists():
        ctx.runlogs = list(read_runlogs(runlog_path))
    else:
        ctx.notes.append(f"缺少归一化 runlog：{runlog_path}")

    idx_path = compile_dir / "bundle_index.json"
    if idx_path.exists():
        entries = json.loads(idx_path.read_text(encoding="utf-8"))
        ctx.bundle_index = {str(e.get("task_id")): e for e in entries}
    else:
        ctx.notes.append(f"缺少 bundle_index：{idx_path}")

    contract_path = compile_dir / "contract.json"
    if contract_path.exists():
        ctx.contract = json.loads(contract_path.read_text(encoding="utf-8"))
    else:
        ctx.notes.append(f"缺少 contract.json：{contract_path}")

    budget_dir = compile_dir / "efficiency_budgets"
    if budget_dir.is_dir():
        for p in sorted(budget_dir.glob("*.json")):
            try:
                ctx.efficiency_budgets[p.stem] = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue

    report_path = batch_dir(root, "01_traces") / "batch_report.json"
    if report_path.exists():
        try:
            ctx.batch_report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            ctx.notes.append(f"batch_report 无法解析：{report_path}")

    if not ctx.runlogs:
        ctx.notes.append("runlogs 为空：准入矩阵将全部为空")
    return ctx


# --------------------------------------------------------------------------
# 检查记录与证据裁定
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class CheckRecord:
    """一条准入检查记录，字段严格等于 ``layers.CHECK_RECORD_FIELDS``。

    注意第 11 项是 ``readiness_action`` 而非规则自带的 ``score_action``：
    合同层在冻结检查输出结构时把"这条失败后对**准入**做什么"和"对**评分**做什么"
    分了两个字段。本模块两个都保留——``readiness_action`` 进记录，
    ``score_action`` 由 ``rule`` 带出，报告里一并呈现。
    """

    check_id: str
    gate: str
    run_id: str
    task_id: str
    input_refs: tuple[str, ...]
    rule_version: str
    observed_value: Any
    check_status: str
    reason_code: str
    affected_metric_ids: tuple[str, ...]
    readiness_action: str
    remediation: str
    evidence_refs: tuple[str, ...] = ()
    #: 不在 ``CHECK_RECORD_FIELDS`` 里，但报告要用来解释"这条为什么没判 PASS"。
    score_action: str = ""
    rule_name: str = ""
    detail: str = ""

    def to_row(self) -> dict[str, Any]:
        row = {
            "check_id": self.check_id,
            "gate": self.gate,
            "run_id": self.run_id,
            "task_id": self.task_id,
            "input_refs": "、".join(self.input_refs),
            "rule_version": self.rule_version,
            "observed_value": _clip(self.observed_value),
            "check_status": self.check_status,
            "reason_code": self.reason_code,
            "affected_metric_ids": "、".join(self.affected_metric_ids),
            "readiness_action": self.readiness_action,
            "remediation": self.remediation,
            "evidence_refs": "、".join(self.evidence_refs),
        }
        return row

    def to_json(self) -> dict[str, Any]:
        d = self.to_row()
        d.update(
            {
                "score_action": self.score_action,
                "rule_name": self.rule_name,
                "affected_metric_ids": list(self.affected_metric_ids),
                "input_refs": list(self.input_refs),
                "evidence_refs": list(self.evidence_refs),
                "detail": self.detail,
            }
        )
        return d


@dataclass
class EvidenceVerdict:
    """一个 ``run_id × metric_id × evidence_group_id`` 的裁定（方案 §8.1 最小处理单元）。"""

    run_id: str
    task_id: str
    metric_id: str
    evidence_group_id: str
    necessity: str
    check_status: str
    satisfied_fields: tuple[str, ...] = ()
    missing_fields: tuple[str, ...] = ()
    unobservable_fields: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    detail: str = ""

    def to_row(self) -> dict[str, Any]:
        return {
            "运行ID": self.run_id,
            "任务ID": self.task_id,
            "维度": self.metric_id,
            "维度中文": L.DIMENSION_CN.get(self.metric_id, ""),
            "证据组": self.evidence_group_id,
            "必要性": self.necessity,
            "证据状态": self.check_status,
            "已满足字段": "、".join(self.satisfied_fields),
            "缺失字段": "、".join(self.missing_fields),
            "无数据源字段": "、".join(self.unobservable_fields),
            "证据引用": "、".join(self.evidence_refs),
            "说明": self.detail,
        }


@dataclass
class AdmissionReport:
    """Layer 3A 的完整结论。"""

    batch_id: str
    generated_at: str
    schema_version: str = ADMISSION_SCHEMA_VERSION
    checks: list[CheckRecord] = field(default_factory=list)
    verdicts: list[EvidenceVerdict] = field(default_factory=list)
    #: ``run_id -> metric_id -> READINESS``
    metric_readiness: dict[str, dict[str, str]] = field(default_factory=dict)
    #: ``run_id -> BATCH_READINESS`` 的成员状态（READY_FULL/READY_PARTIAL/…）
    run_readiness: dict[str, str] = field(default_factory=dict)
    batch_readiness: str = "BLOCKED"
    allows_formal_scoring: bool = False
    allows_internal_trial: bool = False
    summary: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def checks_for(self, check_id: str) -> list[CheckRecord]:
        return [c for c in self.checks if c.check_id == check_id]

    def status_by_check(self, run_id: str | None = None, task_id: str | None = None) -> dict[str, str]:
        out: dict[str, str] = {}
        for c in self.checks:
            if run_id is not None and c.run_id != run_id:
                continue
            if task_id is not None and c.task_id != task_id:
                continue
            out[c.check_id] = c.check_status
        return out


# --------------------------------------------------------------------------
# 单条规则结论的中间表示
# --------------------------------------------------------------------------

@dataclass
class _Verdict:
    status: str
    observed: Any
    evidence_refs: tuple[str, ...] = ()
    detail: str = ""
    #: 若为 True，表示这条**已经决定**了受影响维度的证据组打标，不再按 ``_RULE_IMPACT`` 走。
    skip_impact: bool = False


def _v(status: str, observed: Any, refs: Iterable[str] = (), detail: str = "", *, skip_impact: bool = False) -> _Verdict:
    assert status in L.CHECK_STATUS, f"非法检查状态 {status!r}"
    return _Verdict(status, observed, tuple(refs), detail, skip_impact)


# --------------------------------------------------------------------------
# G-A1 资产清单完整性（批次级）
# --------------------------------------------------------------------------

def _query_row_count(ctx: AdmissionContext) -> int:
    """派发用 query 工作簿里的非空题目行数；读不到就返回 0。"""
    path = Path(str((ctx.batch_report or {}).get("query_xlsx") or ""))
    if not path.is_file():
        return 0
    try:
        from openpyxl import load_workbook
        workbook = load_workbook(path, read_only=True, data_only=True)
        sheet = workbook.active
        header = [str(c.value or "").strip().lower() for c in next(sheet.iter_rows(
            min_row=1, max_row=1))]
        column = next((header.index(name) for name in ("query", "问题", "题目")
                       if name in header), 0)
        count = 0
        for row in sheet.iter_rows(min_row=2, values_only=True):
            value = row[column] if column < len(row) else None
            if value is not None and str(value).strip():
                count += 1
        workbook.close()
        return count
    except Exception:
        return 0


def _a1_001(ctx: AdmissionContext) -> _Verdict:
    """A1-001 预期运行基数：预期 task×platform×repeat 与实际 run 清单一致。

    预期基数取自 ``批次Manifest``。本批没有独立 manifest 文件
    （``freeze_batch_inputs`` 只拷了一份题集 xlsx），因此用两处可用信号重建：
    ① ``batch_report.runners[*].questions`` 里每个 runner 实际派发的题号；
    ② 编译资产里 12 个 task 目录。
    判据仍是"是否一一对应"，只是基座来源换了，这一点必须在 ``observed`` 里说清。
    """
    # 预期平台取自 batch_report 的**被测 runner**，不是 runlog 里出现过的平台名。
    # 若某个平台整批失败、一条 runlog 都没有，用 runlog 反推会让它从分母里消失，
    # 于是"少了一个平台"看起来仍然是 100% 完整——这正是 §8.4 要防的静默剔除。
    observed_harnesses = sorted({str(r.get("harness")) for r in ctx.runlogs})
    reported_harnesses: list[str] = []
    for name, entry in ((ctx.batch_report or {}).get("runners") or {}).items():
        if str(entry.get("role") or "") == "gold":
            continue
        reported_harnesses.append(str(name))
    harnesses = sorted(set(reported_harnesses) or set(observed_harnesses))

    tasks = ctx.task_ids()
    # 计划题数还要覆盖"整题在所有平台都失败"的情形：那种题不会出现在任何 runlog
    # 里。派发用的 query 工作簿是唯一还记着它的地方，按非空 query 行数兜底。
    query_rows = _query_row_count(ctx)
    actual = len(ctx.runlogs)
    cells: dict[tuple[str, str], int] = {}
    for r in ctx.runlogs:
        key = (str(r.get("harness")), str(r.get("task_id")))
        cells[key] = cells.get(key, 0) + 1

    repeat_counts = sorted(set(cells.values())) if cells else []
    task_count = max(len(tasks), query_rows)
    expected = len(harnesses) * task_count * (repeat_counts[0] if len(repeat_counts) == 1 else 1)
    observed = {
        "harnesses": harnesses,
        "task_count": task_count,
        "task_count_from_runlogs": len(tasks),
        "task_count_from_query": query_rows,
        "actual_runs": actual,
        "expected_runs": expected,
        "repeat_counts": repeat_counts,
        "missing_cells": sorted(f"{h}/{t}" for h in harnesses for t in tasks if (h, t) not in cells),
        "duplicate_cells": sorted(f"{h}/{t}" for h, t in {k: v for k, v in cells.items() if v > 1}),
        "manifest_source": ("batch_report.runners（被测平台）+ runlog task + "
                            "query 工作簿行数"),
    }
    if observed["missing_cells"] or observed["duplicate_cells"]:
        return _v("FAIL", observed, detail="实际 run 清单与预期基数不一致")
    if actual != expected:
        return _v("FAIL", observed, detail=f"实际 {actual} ≠ 预期 {expected}")
    return _v("PASS", observed)


def _a1_002(ctx: AdmissionContext) -> _Verdict:
    """A1-002 三包存在性：每个正式 run 恰有一个有效 Task/Answer/Gold 引用。"""
    per_run: list[dict[str, Any]] = []
    bad: list[str] = []
    for r in ctx.runlogs:
        tid = str(r.get("task_id"))
        task_p = ctx.asset_file(tid, "task.json")
        gold_p = ctx.asset_file(tid, "gold_snapshot.json")
        reply = str((r.get("final_output") or {}).get("reply") or "")
        answer_p = None
        env = r.get("environment") or {}
        if env.get("source_trace"):
            cand = ctx.traces_dir / f"{r.get('harness')}_runs" / str(env["source_trace"])
            answer_p = cand if cand.exists() else None
        ok_task = task_p.exists()
        ok_gold = gold_p.exists() or gold_p.with_name("gold_calibration_rc6.json").exists()
        ok_ans = answer_p is not None or bool(reply.strip())
        if not (ok_task and ok_gold and ok_ans):
            bad.append(
                f"{r.get('run_id')}: task={ok_task} gold={ok_gold} answer={ok_ans}"
            )
        per_run.append(
            {"run_id": r.get("run_id"), "task": ok_task, "gold": ok_gold, "answer": ok_ans}
        )
    observed = {"runs": len(per_run), "incomplete": bad, "sample": per_run[:3]}
    if bad:
        return _v("FAIL" if len(bad) > 3 else "WARN", observed, detail=f"{len(bad)} 个 run 三包不齐")
    return _v("PASS", observed)


_TEMP_PATTERNS = (re.compile(r"^~\$"), re.compile(r"\.tmp$", re.I), re.compile(r"^\.probe_", re.I))


def _a1_003(ctx: AdmissionContext) -> _Verdict:
    """A1-003 临时和孤儿文件：忽略 ``~$`` 锁文件；无无法归属 run/task 的正式资产。

    实测本批 259 个文件里 ``~$*`` 与 ``*.tmp`` 计数为 0。但 ``02_artifacts/`` 下
    确实有探针残留这类"不属于任何 run 的产物"，所以这里按"能否归属"逐条判，
    不写死成 PASS。
    """
    temp: list[str] = []
    orphan: list[str] = []
    for p in ctx.batch_root.rglob("*"):
        if not p.is_file():
            continue
        if any(pat.search(p.name) for pat in _TEMP_PATTERNS):
            temp.append(_rel(p, ctx.batch_root))
            continue
        rel = _rel(p, ctx.batch_root)
        parts = Path(rel).parts
        if len(parts) < 2:
            orphan.append(rel)
    observed = {"temp_files": sorted(temp), "unattributable": sorted(orphan)[:20],
                "temp_count": len(temp), "unattributable_count": len(orphan)}
    if temp:
        return _v("WARN", observed, detail="存在临时/锁文件，需确认非正式资产")
    if orphan:
        return _v("WARN", observed, detail="存在无法归属 run/task 的顶层散落文件")
    return _v("PASS", observed)


#: ``asset_refs`` 的 14 个键（实测三题完全一致）。
_ASSET_REF_KEYS = (
    "gold", "validators", "judge_rubric", "hardgates", "fixture", "calibration_scenarios",
    "scorecards", "double_judge", "source_policy", "validator_contract", "validator_runtime",
    "gold_calibration", "formal_release_authorization", "three_base_execution_chain",
)

#: 指向"发布授权"而非"评分输入"的引用。缺失它不该把整批拉成 BLOCKED——
#: 它是 Layer3B-HARDGATE 的裁决对象（见 ``validity`` 模块），不是评分的前置材料。
_RELEASE_ONLY_REFS = ("formal_release_authorization",)


def _resolve_asset_ref(ctx: AdmissionContext, task_id: str, ref: str) -> tuple[Path | None, str]:
    """解析一条资产引用，返回 ``(命中路径, 命中档位)``。

    三档，顺序固定：

    ``asset_root``
        编译产物内直接命中。实测 14 条里只有 5 条走这一档
        （validators / judge_rubric / hardgates / gold_calibration +
        ``../../config/validator-judge-contract.v1.0.0.json``）。
    ``asset_root 相对重写``
        ``../../config/x`` → ``asset_root/config/x``。编译产物只物化了
        ``assets/`` 与 ``config/`` 一个文件，所以这一档基本救不回来，但必须先试，
        否则会把"编译时漏物化"和"原包就没有"混为一谈。
    ``frozen_baseline``
        冻结基座回退。实测能救回 8 条：``assets/<tid>/{gold_contract,
        fixture_contract,calibration_scenarios}.json``、``config/{scorecards,
        double-judge,source-policy}``、``runtime/smoke12_validator_engine.py``、
        ``execution_chain``。**不实现这一档就是 bug**——会把 8 条本可解析的引用误判 FAIL。
    """
    name = str(ref or "").strip()
    if not name:
        return None, "empty"

    # 档 1 / 档 2：编译产物内。
    direct = ctx.asset_file(task_id, name)
    if direct.exists():
        return direct, "asset_root"
    if name.startswith("../"):
        stripped = name
        while stripped.startswith("../"):
            stripped = stripped[3:]
        rewritten = ctx.asset_root / stripped
        if rewritten.exists():
            return rewritten, "asset_root_rewritten"
        # 编译产物里的相对路径原样也试一次（防止 .. 层级写错）。
        literal = (ctx.asset_file(task_id, name)).resolve()
        if literal.exists():
            return literal, "asset_root_relative"

    # 档 3：冻结基座。
    fb = ctx.fallback_root
    if fb is not None:
        stripped = name
        while stripped.startswith("../"):
            stripped = stripped[3:]
        for cand, tier in (
            (fb / "assets" / task_id / stripped, "frozen_baseline/assets"),
            (fb / stripped, "frozen_baseline"),
            (fb / "assets" / task_id / name, "frozen_baseline/assets"),
        ):
            if cand.exists():
                return cand, tier
    return None, "unresolved"


def _a1_004(ctx: AdmissionContext) -> _Verdict:
    """A1-004 引用可解析：所有 Manifest 引用可访问且哈希可计算。

    逐条解析 14 个 ``asset_refs`` + ``judge_rubric`` 自带的两条引用。
    结论分三档，**不混用**：

    - 三档全落空 → ``FAIL``（并把受影响维度打成 ``BLOCKED``）。
    - 只在"发布授权"上落空 → ``WARN``：该引用指向人工发布授权文件
      （``hardgates.json.authority = candidate_only_human_confirmation_required``
      与它互证），属 Layer3B-HARDGATE 的裁决对象，不该用它把整批拉成 BLOCKED。
    - 其余全命中 → ``PASS``，但把"几条走了回退"写进 ``observed``。
    """
    unresolved: list[str] = []
    release_unresolved: list[str] = []
    tiers: dict[str, str] = {}
    refs: list[str] = []
    for tid in ctx.task_ids():
        task = ctx.load_asset(tid, "task.json") or {}
        asset_refs = dict(task.get("asset_refs") or {})
        rubric = ctx.load_asset(tid, "judge_rubric.json") or {}
        extra = {
            "double_judge_ref": rubric.get("double_judge_ref"),
            "gold_calibration_ref": rubric.get("gold_calibration_ref"),
        }
        items = {k: asset_refs.get(k) for k in _ASSET_REF_KEYS if asset_refs.get(k)}
        for k, val in extra.items():
            if val:
                items.setdefault(k, val)
        for key, ref in items.items():
            path, tier = _resolve_asset_ref(ctx, tid, ref)
            label = f"{tid}:{key}"
            refs.append(f"{label}={ref}")
            tiers[label] = tier
            if path is None:
                (release_unresolved if key in _RELEASE_ONLY_REFS else unresolved).append(
                    f"{label}={ref}"
                )
    by_tier: dict[str, int] = {}
    for tier in tiers.values():
        by_tier[tier] = by_tier.get(tier, 0) + 1
    observed = {
        "refs_checked": len(tiers),
        "by_tier": by_tier,
        "unresolved": unresolved,
        "release_only_unresolved": release_unresolved,
        "remediation": "在 build_arch90_asset_root 里补物化，或修正相对路径层级",
    }
    if unresolved:
        return _v("FAIL", observed, detail=f"{len(unresolved)} 条评分输入引用无法解析")
    if release_unresolved:
        return _v("WARN", observed, detail="仅发布授权类引用缺失，交 Layer3B-HARDGATE 裁决")
    return _v("PASS", observed)


# --------------------------------------------------------------------------
# G-A2 单包结构与内容完整性（run 级）
# --------------------------------------------------------------------------

def _run_answer_text(run: Mapping[str, Any]) -> str:
    return str((run.get("final_output") or {}).get("reply") or "")


def _a2_001(ctx: AdmissionContext, run: Mapping[str, Any]) -> _Verdict:
    """A2-001 测评集包 Schema 完整：必填字段存在、类型正确、ID 唯一、评分合同可展开。"""
    tid = str(run.get("task_id"))
    task = ctx.load_asset(tid, "task.json")
    problems: list[str] = []
    if task is None:
        problems.append("task.json 缺失或不可解析")
    else:
        ident = task.get("identity") or {}
        for key in ("task_id", "asset_version", "target_release_id", "expected_mode", "primary_task_type"):
            if not ident.get(key):
                problems.append(f"identity.{key} 为空")
        if ident.get("task_id") and str(ident["task_id"]) != tid:
            problems.append(f"identity.task_id={ident['task_id']} 与目录 {tid} 不符")
        if not (task.get("task_contract") or {}).get("user_goal"):
            problems.append("task_contract.user_goal 为空")
    rules = ((ctx.contract.get("task_specs") or {}).get(tid) or {}).get("rules")
    if not rules:
        problems.append("contract.task_specs[tid].rules 不可展开")
    elif not isinstance(rules, dict):
        problems.append(f"rules 类型应为 dict，实际 {type(rules).__name__}")

    # ID 唯一性：runlog 里同 (harness, task) 不应出现重复 run_id。
    ids = [str(r.get("run_id")) for r in ctx.runlogs if str(r.get("task_id")) == tid]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        problems.append(f"重复 run_id：{dupes}")

    observed = {"task_id": tid, "rules_present": bool(rules), "problems": problems}
    if problems:
        return _v("FAIL" if len(problems) > 3 else "WARN", observed, detail="；".join(problems))
    return _v("PASS", observed)


def _a2_002(ctx: AdmissionContext, run: Mapping[str, Any]) -> _Verdict:
    """A2-002 原始与采集答案：两份均可定位；哈希一致或差异有可逆说明。

    实测 runlog **没有** ``answer_hash`` 字段（只有 ``reasoning``/``final_output``），
    所以"哈希一致"这一半**没有数据源** → 整体记 ``UNKNOWN``。
    绝不因为"能读到答案正文"就判 PASS：那只能证明"出现了答案"，不能证明
    "采集答案与原始答案一致"，正是方案 §8.3 步骤 4 禁止的推论。
    """
    tid = str(run.get("task_id"))
    env = run.get("environment") or {}
    reply = _run_answer_text(run)
    raw = None
    if env.get("source_trace"):
        cand = ctx.traces_dir / f"{run.get('harness')}_runs" / str(env["source_trace"])
        raw = cand if cand.exists() else None
    located = {"collected_answer": bool(reply.strip()), "raw_trace": raw is not None}
    refs = [_rel(raw, ctx.batch_root)] if raw else []
    observed = {
        "task_id": tid,
        "located": located,
        "collected_chars": len(reply),
        "raw_trace_bytes": raw.stat().st_size if raw else 0,
        "collected_hash": _sha256_bytes(reply.encode("utf-8"))[:16] if reply else None,
        "raw_hash": _sha256_file(raw)[:16] if raw else None,
        "hash_field_in_runlog": "answer_hash" in run,
    }
    if not all(located.values()):
        return _v("FAIL", observed, refs, detail="原始或采集答案无法定位")
    return _v(
        "UNKNOWN",
        observed,
        refs,
        detail="runlog 无 answer_hash，无法判定原始/采集一致；仅有可逆差异说明可判 PASS",
    )


def _a2_003(ctx: AdmissionContext, run: Mapping[str, Any]) -> _Verdict:
    """A2-003 截断检查：采集答案未截断；若 Excel 截断，存在完整原文引用和哈希。

    实测 runlog 没有 ``truncated``/``raw_bytes``/``captured_bytes`` 三个字段中的任何一个，
    所以"是否截断"没有直接信号 → ``UNKNOWN``。可用的替代信号只有正文长度与
    原始 trace 字节数，两者都不是判据，只作披露。
    """
    reply = _run_answer_text(run)
    env = run.get("environment") or {}
    raw = None
    if env.get("source_trace"):
        cand = ctx.traces_dir / f"{run.get('harness')}_runs" / str(env["source_trace"])
        raw = cand if cand.exists() else None
    observed = {
        "task_id": run.get("task_id"),
        "collected_chars": len(reply),
        "reply_ends_with_ellipsis": reply.rstrip().endswith(("…", "...")),
        "raw_trace_bytes": raw.stat().st_size if raw else 0,
        "truncated_field_in_runlog": "truncated" in run,
        "source_workbook": env.get("source_workbook"),
    }
    if not reply.strip():
        # 空答案不是"截断"，是运行没产出——这属于 A2-004 的运行终态问题。
        return _v("WARN", observed, detail="答案为空；截断与否无数据源，空答案另见 A2-004")
    return _v(
        "UNKNOWN",
        observed,
        detail="runlog 无 truncated/raw_bytes/captured_bytes，截断与否无数据源",
    )


#: 运行终态的词表。``status`` 与 ``trace_status`` 两套并存，实测 3 行不一致。
_TERMINAL_OK = {"完成", "完成(有告警)"}
_TERMINAL_BAD = {"失败", "上游失败", "异常退出", "未完成", "空转无进展"}


def _a2_004(ctx: AdmissionContext, run: Mapping[str, Any]) -> _Verdict:
    """A2-004 运行终态：终态明确；超时、停在确认和失败不得伪装为完成。

    两个中文词表并存，且实测 3 行 ``status != trace_status``：
    ``OpenClaw-Codex-LEG-054-006``(未完成/完成)、
    ``OpenClaw-Codex-LEG-017-001``(未完成/完成)、
    ``OpenClaw-Codex-IRAB-001-009``(失败/上游失败)。

    **不用** ``telemetry.session_status``：本批首条即 ``"running"``，那是平台会话
    状态（整批停在 running），不是运行终态。
    """
    status = str(run.get("status") or "")
    trace_status = str(run.get("trace_status") or "")
    reply = _run_answer_text(run)
    approvals = run.get("approvals") or []
    observed = {
        "run_id": run.get("run_id"),
        "status": status,
        "trace_status": trace_status,
        "reply_chars": len(reply),
        "approvals": len(approvals),
        "session_status": (run.get("telemetry") or {}).get("session_status"),
    }
    if not status or not trace_status:
        return _v("FAIL", observed, detail="终态字段缺失")
    if status != trace_status:
        return _v("FAIL", observed, detail=f"status={status} 与 trace_status={trace_status} 冲突")
    if status in _TERMINAL_BAD:
        return _v("FAIL", observed, detail=f"运行未正常终态：{status}")
    if status not in _TERMINAL_OK:
        return _v("UNKNOWN", observed, detail=f"未知终态词：{status}")
    if not reply.strip():
        return _v("FAIL", observed, detail="声明完成但答案为空")
    return _v("PASS", observed)


def _a2_005(ctx: AdmissionContext, run: Mapping[str, Any]) -> _Verdict:
    """A2-005 附件实体与哈希：声明附件均已回采、可打开、有大小和 SHA256。

    实测 ``artifacts[]`` 只有四键 ``declared_path/exists/resolved_path/size_bytes``,
    **没有 sha256**（而 ``DEL-FILE.required_fields`` 要 sha256）→ 哈希那一格无数据源。
    另外实测 ``02_artifacts/Codex/`` 是空目录却仍有 5 条 Codex run 声明了 artifact，
    所以"声明 vs 实体"必须逐条对账，不能只看 ``exists`` 布尔。
    """
    tid = str(run.get("task_id"))
    arts = list(run.get("artifacts") or [])
    detail: list[str] = []
    problems: list[str] = []
    hashes: list[str] = []
    for a in arts:
        resolved = Path(str(a.get("resolved_path") or a.get("declared_path") or ""))
        exists = bool(a.get("exists"))
        size = a.get("size_bytes")
        really = resolved.exists()
        if exists and not really:
            problems.append(f"{resolved.name}: 声明存在但磁盘上没有")
        if really and size is not None and resolved.is_file() and resolved.stat().st_size != size:
            problems.append(f"{resolved.name}: 声明 {size}B 实际 {resolved.stat().st_size}B")
        if really and resolved.is_file():
            hashes.append(f"{resolved.name}:{_sha256_file(resolved)[:16]}")
    artifact_dir = ctx.artifacts_dir / str(run.get("harness") or "")
    observed = {
        "task_id": tid,
        "artifact_count": len(arts),
        "artifact_dir_exists": artifact_dir.exists(),
        "artifact_dir_files": len(list(artifact_dir.glob("*"))) if artifact_dir.exists() else 0,
        "hashes_now_computed": hashes,
        "sha256_in_runlog": any("sha256" in a for a in arts),
        "problems": problems,
    }
    if not arts:
        return _v("PASS", observed, detail="本题合同未要求附件，或本 run 无声明附件")
    if problems:
        return _v("FAIL", observed, detail="；".join(problems))
    if not observed["sha256_in_runlog"]:
        return _v(
            "UNKNOWN",
            observed,
            detail="artifacts[] 无 sha256 字段；实体可打开但哈希链无记录，无法判 PASS",
        )
    return _v("PASS", observed)


def _a2_006(ctx: AdmissionContext, run: Mapping[str, Any]) -> _Verdict:
    """A2-006 Trace 事件链完整：关键开始、返回、错误和终态事件可关联。

    实测 ``events[]`` 元素只有四键 ``error/event/status/tool_name``，``tool_calls[]``
    只有六键 ``args/error/name/result/seq/status``——**两者都没有**
    ``event_id``/``parent_id``/``tool_call_id``（而 ``PATH-TRACE.required_fields``
    正是要这三个）。所以"可关联"这一半无数据源，本条只能 ``UNKNOWN``。
    绝不因"有 events 数组"就判 PASS。

    可用的替代信号（只作披露，不作判据）：``seq`` 序号连续性、``tool_calls`` 与
    ``events`` 条数是否一致、``error`` 非空即为错误事件、``trace_visibility``。
    原始 trace（``01_traces/<harness>_runs/*.jsonl``）确实带 ``seq``/``time``/``type``，
    但三家 harness 结构异构，且下游评分消费的是归一化 runlog，故不在此重解析。
    """
    tid = str(run.get("task_id"))
    events = list(run.get("events") or [])
    calls = list(run.get("tool_calls") or [])
    seqs = [c.get("seq") for c in calls if isinstance(c.get("seq"), int)]
    dup_seqs = sorted({s for s in seqs if seqs.count(s) > 1})
    gaps: list[int] = []
    if seqs:
        ordered = sorted(seqs)
        gaps = [b for a, b in zip(ordered, ordered[1:]) if b - a > 1]
    observed = {
        "task_id": tid,
        "event_count": len(events),
        "tool_call_count": len(calls),
        "count_match": len(events) == len(calls),
        "duplicate_seqs": dup_seqs,
        "seq_gaps": gaps,
        "error_events": sum(1 for e in events if e.get("error")),
        "failed_calls": sum(1 for c in calls if str(c.get("status")) == "failed"),
        "event_keys": sorted(events[0].keys()) if events else [],
        "call_keys": sorted(calls[0].keys()) if calls else [],
        "trace_visibility": run.get("trace_visibility"),
        "missing_link_fields": [
            f for f in ("event_id", "parent_id", "tool_call_id")
            if not (events and f in events[0]) and not (calls and f in calls[0])
        ],
    }
    if run.get("trace_visibility") != "full":
        return _v(
            "UNKNOWN",
            observed,
            detail=f"trace_visibility={run.get('trace_visibility')}，关键路径不可观察",
        )
    return _v(
        "UNKNOWN",
        observed,
        detail="events/tool_calls 缺 event_id/parent_id/tool_call_id，链可关联性无数据源",
    )


def _a2_007(ctx: AdmissionContext, run: Mapping[str, Any]) -> _Verdict:
    """A2-007 计量值有效：缺失与 0 分开表达；单位口径明确；开始不晚于结束。

    实测 ``metrics`` 六键里 ``billable_tokens_subagent`` 36 行**全为 null**，
    ``telemetry.subagent_*`` 三键同样可能全 null——这正是"缺失与 0 分开"的真实素材。
    时间用 ``telemetry.started_at``/``ended_at``（``"YYYY-MM-DD HH:MM:SS"`` 本地字符串）。
    """
    m = run.get("metrics") or {}
    t = run.get("telemetry") or {}
    keys = ("latency_seconds", "tool_calls", "billable_tokens", "billable_tokens_parent",
            "billable_tokens_subagent", "retries")
    missing = [k for k in keys if m.get(k) is None]
    start, end = _parse_ts(t.get("started_at")), _parse_ts(t.get("ended_at"))
    problems: list[str] = []
    if not t.get("started_at") or not t.get("ended_at"):
        problems.append("缺少 started_at/ended_at")
    elif start and end and start > end:
        problems.append(f"开始 {t.get('started_at')} 晚于结束 {t.get('ended_at')}")
    latency = m.get("latency_seconds")
    if latency is not None and start and end:
        wall = (end - start).total_seconds()
        if abs(wall - float(latency)) > 2:
            problems.append(f"latency_seconds={latency} 与 started/ended 差 {wall:.0f}s 不符")
    observed = {
        "task_id": run.get("task_id"),
        "missing_metric_keys": missing,
        "started_at": t.get("started_at"),
        "ended_at": t.get("ended_at"),
        "model": t.get("model"),
        "subagent_tokens": t.get("subagent_tokens"),
        "total_tokens": t.get("total_tokens"),
        "problems": problems,
    }
    # 全 null 的键不等于 0，但也不阻断——只要不是"关键指标缺席已有替代"。按规则判 HOLD 级。
    if problems:
        return _v("FAIL", observed, detail="；".join(problems))
    if len(missing) >= len(keys):
        return _v("FAIL", observed, detail="计量值全缺")
    if "billable_tokens" in missing or "latency_seconds" in missing:
        return _v("FAIL", observed, detail=f"关键计量缺失：{missing}")
    if missing:
        return _v("WARN", observed, detail=f"非关键计量缺失（缺失≠0）：{missing}")
    return _v("PASS", observed)


#: Gold 事实的三个取值（实测）：partial×8 / complete×2 / gold_insufficient×2。
#: ``complete`` 不单列常量：A2-008 的判据是 ``claim_id`` 结构而非这个字面值，
#: 列一个从不被读的 ``("complete",)`` 只会让人以为这里有一支分支其实没有。
_GOLD_ASSESSMENT_PARTIAL = ("partial",)
_GOLD_ASSESSMENT_FAIL = ("gold_insufficient",)


def _a2_008(ctx: AdmissionContext, run: Mapping[str, Any]) -> _Verdict:
    """A2-008 Gold Schema 完整：claim_id 唯一，来源、时点、单位、期间、状态、版本、证据引用齐全。

    实测 ``gold_snapshot`` 有 ``task_id``/``gold_snapshot_id``/``as_of``/``facts``/
    ``source_refs``/``content_sha256``，但 **facts 是扁平 dict**（如
    ``security_code``/``price``/``previous_close``），既没有 ``claim_id``，
    也没有逐事实的 ``unit``/``period``/``status``/``source_ref``。
    所以本条按"能核到哪一格"判，缺格的记 ``UNKNOWN``：

    - ``freeze_assessment = gold_insufficient`` → ``FAIL``（Gold 本身不足）
    - ``partial`` → ``UNKNOWN``（可核事实未达合同要求，缺的格子已列在 ``missing[]``）
    - ``complete`` 且 ``missing`` 为空 → 仍需 ``claim_id`` 才 ``PASS``；本批无此结构 → ``UNKNOWN``

    可核来源是 ``gold_calibration_rc6.evidence_cards[]``（每条 10 键，含
    ``run_id``/``relative_path``/``sha256``）。
    """
    tid = str(run.get("task_id"))
    g = ctx.load_asset(tid, "gold_snapshot.json") or {}
    cal = ctx.load_asset(tid, "gold_calibration_rc6.json") or {}
    facts = g.get("facts") or {}
    assessment = str(g.get("freeze_assessment") or "")
    missing = list(g.get("missing") or [])
    flat_keys = sorted(facts.keys()) if isinstance(facts, dict) else []
    has_claim_id = "claim_id" in json.dumps(facts, ensure_ascii=False)
    cards = list(cal.get("evidence_cards") or [])
    cards_with_hash = [c for c in cards if c.get("sha256") and c.get("relative_path")]
    observed = {
        "task_id": tid,
        "gold_snapshot_id": g.get("gold_snapshot_id"),
        "as_of": g.get("as_of"),
        "content_sha256": str(g.get("content_sha256"))[:16],
        "freeze_assessment": assessment,
        "missing_count": len(missing),
        "missing": missing[:6],
        "facts_keys": flat_keys[:12],
        "has_claim_id": has_claim_id,
        "evidence_cards": len(cards),
        "evidence_cards_with_hash": len(cards_with_hash),
        "calibration_formal_scoring_allowed": cal.get("formal_scoring_allowed"),
    }
    if not g:
        return _v("FAIL", observed, detail="gold_snapshot.json 不可解析")
    if not g.get("content_sha256"):
        return _v("FAIL", observed, detail="Gold 快照无 content_sha256")
    if assessment in _GOLD_ASSESSMENT_FAIL:
        return _v("FAIL", observed, detail=f"Gold 评估为 {assessment}，事实不足以支撑核验")
    if assessment in _GOLD_ASSESSMENT_PARTIAL:
        return _v("UNKNOWN", observed, detail=f"Gold 评估为 partial，{len(missing)} 项待补")
    if not has_claim_id:
        return _v("UNKNOWN", observed, detail="facts 无 claim_id/unit/period/status/source_ref 结构")
    return _v("PASS", observed)


# --------------------------------------------------------------------------
# G-A3 跨包一致性（run 级）
# --------------------------------------------------------------------------

def _a3_001(ctx: AdmissionContext, run: Mapping[str, Any]) -> _Verdict:
    """A3-001 task_id 一致：三个包的 task_id 完全一致。"""
    tid = str(run.get("task_id"))
    task = ctx.load_asset(tid, "task.json") or {}
    gold = ctx.load_asset(tid, "gold_snapshot.json") or {}
    ids = {
        "runlog.task_id": tid,
        "task.json.identity.task_id": (task.get("identity") or {}).get("task_id"),
        "gold_snapshot.task_id": gold.get("task_id"),
    }
    distinct = {str(v) for v in ids.values() if v}
    observed = {"ids": ids, "asset_dir": _rel(ctx.asset_file(tid, "task.json"), ctx.batch_root)}
    if len(distinct) != 1 or any(not v for v in ids.values()):
        return _v("FAIL", observed, detail=f"task_id 不一致：{ids}")
    return _v("PASS", observed)


#: ``run_id`` 的形状 ``{harness}-{task_id}-{seq}``。**只判形状，不抓题号**：
#: harness 名里也有连字符（``OpenClaw-Codex``），题号里也有
#: （``LEG-017``），两个 ``.+`` 谁吃哪一段是歧义的——``[A-Za-z]+`` 只能吃到
#: 平台名，题号就被读成 ``Codex-LEG-017``。实测：6 条 A3-002
#: FAIL 全部来自这两家，而 run_id 本身是对的。题号交给
#: :func:`_task_of_run_id` 按**已知 harness 前缀**切。
_RUN_ID_RE = re.compile(r"^.+-\d+$")


def _task_of_run_id(run_id: str, harness: str) -> str:
    """从 ``run_id`` 里取出题号：去掉已知的 harness 前缀与结尾的 ``-序号``。

    为什么不用正则猜：见 :data:`_RUN_ID_RE`。harness 是 ``runlog`` 里的实测值，
    不是从 run_id 反推的，所以按它切不会有歧义。
    """
    rid = str(run_id or "")
    prefix = f"{harness}-"
    if harness and rid.startswith(prefix):
        rid = rid[len(prefix):]
    return re.sub(r"-\d+$", "", rid)


def _a3_002(ctx: AdmissionContext, run: Mapping[str, Any]) -> _Verdict:
    """A3-002 run_id 绑定：动态 Gold 与对应运行唯一绑定；静态 Gold 按合同共享。

    Gold 侧的绑定证据是 ``gold_calibration_rc6.evidence_cards[].run_id``——
    那是 **Gold 构建时**的 run，不是被测 run，两者不该相等；要核的是
    "``gold_type`` 是 runtime_dynamic 还是 static，以及 run_id 是否唯一可追"。
    """
    tid = str(run.get("task_id"))
    gold_contract = ctx.load_asset(tid, "gold_contract.json") or {}
    cal = ctx.load_asset(tid, "gold_calibration_rc6.json") or {}
    cards = list(cal.get("evidence_cards") or [])
    card_runs = [str(c.get("run_id")) for c in cards if c.get("run_id")]
    gold_type = str(gold_contract.get("gold_type") or "")
    rid = str(run.get("run_id"))
    parsed_task = _task_of_run_id(rid, str(run.get("harness") or ""))
    m = _RUN_ID_RE.match(rid)
    observed = {
        "task_id": tid,
        "run_id": rid,
        "run_id_parseable": bool(m),
        "run_id_task": parsed_task,
        "run_id_prefix_matches_task": parsed_task == tid,
        "gold_type": gold_type,
        "gold_source_binding": "shared_three_base_batch_snapshot" in json.dumps(
            gold_contract.get("runtime_modes") or []
        ),
        "gold_card_run_ids": sorted(set(card_runs))[:4],
        "gold_card_run_count": len(set(card_runs)),
        "gold_source_gold_ref": cal.get("source_gold_ref"),
    }
    if not gold_contract:
        return _v("FAIL", observed, detail="gold_contract.json 不可解析，绑定关系无从核对")
    if m is None:
        return _v("FAIL", observed, detail=f"run_id 不符合 {{harness}}-{{task}}-{{seq}}：{rid}")
    if parsed_task != tid:
        return _v("FAIL", observed, detail=f"run_id 里的题号 {parsed_task} ≠ {tid}")
    if gold_type == "runtime_dynamic" and not card_runs:
        return _v("UNKNOWN", observed, detail="动态 Gold 但无 evidence_cards 可追绑定")
    if len(set(card_runs)) != len(card_runs):
        return _v("WARN", observed, detail="evidence_cards 里有重复 run_id")
    return _v("PASS", observed)


#: 复算 bundle 哈希的缓存。口径见 :func:`_bundle_sha`。
_BUNDLE_SHA_CACHE: dict[tuple[str, str], str] = {}

#: 冻结 manifest 的缓存。``None`` 表示"核不了"，与"不一致"是两件事。
_MANIFEST_CACHE: dict[str, dict[str, Any] | None] = {}


def _bundle_sha(ctx: AdmissionContext, task_id: str) -> str:
    """按 ``compile_rubrics.TaskBundle.hash()`` 的口径复算 bundle 哈希。

    **复算而不是只信索引里写着的那串**——"引用了某个版本"和"内容真的是那个
    版本"是两件事，A3-003 要核的是后者。口径必须与 ``compile_rubrics.py:528``
    完全一致（rubric + validators + hardgates + weights + ownership 的规范 JSON），
    否则复算必然不符。
    """
    key = (str(ctx.batch_root), task_id)
    if key in _BUNDLE_SHA_CACHE:
        return _BUNDLE_SHA_CACHE[key]
    entry = ctx.bundle(task_id)
    payload = {
        "rubric": ctx.load_asset(task_id, "judge_rubric.json") or {},
        "validators": ctx.load_asset(task_id, "validators.json") or {},
        "hardgates": ctx.load_asset(task_id, "hardgates.json") or {},
        "weights": entry.get("weights") or {},
        "ownership": entry.get("ownership") or {},
    }
    digest = _sha256_bytes(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    )
    _BUNDLE_SHA_CACHE[key] = digest
    return digest


def _frozen_manifest(ctx: AdmissionContext) -> dict[str, Any] | None:
    """读冻结库的 ``assets/manifest.json``；取不到返回 ``None``。"""
    if ctx.fallback_root is None:
        return None
    key = str(ctx.fallback_root)
    if key in _MANIFEST_CACHE:
        return _MANIFEST_CACHE[key]
    path = Path(ctx.fallback_root) / "assets" / "manifest.json"
    data: dict[str, Any] | None = None
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded = None
        if isinstance(loaded, dict):
            data = loaded
    _MANIFEST_CACHE[key] = data
    return data


def _a3_003(ctx: AdmissionContext, run: Mapping[str, Any]) -> _Verdict:
    """A3-003 版本一致：Task、评分合同和运行引用版本一致且哈希匹配。

    ⚠️ **不得拿 ``contract.json.batch_id`` 去比 ``gold_snapshot.batch_id``**。
    实测：前者是 ``pipeline.compile_assets`` 写进去的**跑批目录名**
    （``20261014-100211``，见 ``contract.json``），后者是 Gold 资产的构建批次
    （``SMOKE12-CAL-20260915-INTRADAY-001``，12 题全同）。这两个字段回答的
    是两个不同的问题，本来就不该相等；一比必然给 36 个 run 全打上
    ``CONTRACT_VERSION_MISMATCH``。

    可用且**已逐题实测通过**的版本链条（12/12）：

    1. ``identity.target_release_id`` == 冻结 manifest 的 ``target_release_id``；
    2. ``identity.asset_version`` == 冻结 manifest 逐题的 ``asset_version``；
    3. ``bundle_index.bundle_sha256`` == 现算复算值（见 :func:`_bundle_sha`）；
    4. ``validators.validator_version`` == ``contract.engine_version``；
    5. ``gold_calibration_rc6.candidate_release_id`` 是 ``target_release_id`` 的 rc 前缀。

    ⚠️ **也不要拿 ``assets/<tid>/task.json`` 的字节哈希去比 manifest 里的
    ``sha256``**。实测 12/12 不等，但**不是**资产被改过：``compile_rubrics``
    编译时会往 task.json 注一个 ``metadata_source`` 键（题集 xlsx 的回采信息），
    剥掉该键后与冻结库**逐字节语义相等**（12/12）。manifest 记的是冻结库原件
    的哈希，比的应该是同一个对象。

    取不到冻结 manifest 时（``fallback_root`` 未配或路径不存在）记 ``UNKNOWN``
    而不是 ``FAIL``——"我核不了"与"它不一致"是两件事。
    """
    tid = str(run.get("task_id"))
    task = ctx.load_asset(tid, "task.json") or {}
    ident = task.get("identity") or {}
    entry = ctx.bundle(tid)
    validators = ctx.load_asset(tid, "validators.json") or {}
    calib = ctx.load_asset(tid, "gold_calibration_rc6.json") or {}
    manifest = _frozen_manifest(ctx)

    manifest_release = ""
    manifest_task: dict[str, Any] | None = None
    if manifest is not None:
        manifest_release = str(manifest.get("target_release_id") or "")
        for item in manifest.get("tasks") or []:
            if str(item.get("task_id")) == tid:
                manifest_task = item
                break

    entry_sha = str(entry.get("bundle_sha256") or "").upper()
    recomputed = _bundle_sha(ctx, tid) if entry_sha else ""
    observed = {
        "task_id": tid,
        "asset_version": ident.get("asset_version"),
        "target_release_id": ident.get("target_release_id"),
        "manifest_reachable": manifest is not None,
        "manifest_target_release_id": manifest_release or None,
        "manifest_asset_version": (manifest_task or {}).get("asset_version"),
        "validator_version": validators.get("validator_version"),
        "contract_engine_version": ctx.contract.get("engine_version"),
        "candidate_release_id": calib.get("candidate_release_id"),
        "bundle_sha256_head": entry_sha[:16] or None,
        "bundle_sha256_recomputed_head": recomputed[:16] or None,
    }

    problems: list[str] = []
    unknowns: list[str] = []

    if not ident.get("asset_version"):
        problems.append("identity.asset_version 缺失")
    if not entry_sha:
        problems.append("bundle_index 无 bundle_sha256")
    elif recomputed and recomputed != entry_sha:
        problems.append(
            f"bundle_sha256 复算不符（索引 {entry_sha[:16]} ≠ 复算 {recomputed[:16]}）"
        )

    vv = str(validators.get("validator_version") or "")
    ev = str(ctx.contract.get("engine_version") or "")
    if vv and ev and vv != ev:
        problems.append(f"validator_version {vv!r} ≠ contract.engine_version {ev!r}")

    cand = str(calib.get("candidate_release_id") or "")
    rel = str(ident.get("target_release_id") or "")
    if cand and rel and not cand.startswith(rel):
        problems.append(f"candidate_release_id {cand!r} 不是 {rel!r} 的 rc 前缀")

    if manifest is None:
        unknowns.append("冻结 manifest 不可达，无法核对发布版本链条")
    elif not manifest_release:
        unknowns.append("冻结 manifest 无 target_release_id")
    else:
        if rel != manifest_release:
            problems.append(f"target_release_id {rel!r} ≠ 冻结 manifest {manifest_release!r}")
        if manifest_task is None:
            problems.append(f"冻结 manifest 不含本题 {tid}")
        else:
            m_ver = str(manifest_task.get("asset_version") or "")
            if m_ver != str(ident.get("asset_version") or ""):
                problems.append(
                    f"asset_version {ident.get('asset_version')!r} ≠ 冻结 manifest {m_ver!r}"
                )

    if problems:
        return _v("FAIL", observed, detail="；".join(problems))
    if unknowns:
        return _v("UNKNOWN", observed, detail="；".join(unknowns))
    return _v("PASS", observed)


def _a3_004(ctx: AdmissionContext, run: Mapping[str, Any]) -> _Verdict:
    """A3-004 Gold 时间边界：Gold 事实在 ``run_as_of`` 时可得；测后查询不冒充原时点可得。

    ``cutoff_compliance`` 的形状**三题三种**（实测）：LEG-033 是空 dict ``{}``、
    LEG-054 是 ``{"status": "not_applicable_static_prompt_fixture"}``、
    LEG-017 是 ``{"cutoff", "result": "unverified", "reason"}``。
    所以这里按形状分派，空 dict 与 ``unverified`` 都**不能**当通过。
    """
    tid = str(run.get("task_id"))
    gold = ctx.load_asset(tid, "gold_snapshot.json") or {}
    cc = gold.get("cutoff_compliance")
    run_as_of = str(run.get("batch_as_of") or "")
    gold_as_of = str(gold.get("as_of") or "")
    observed = {
        "task_id": tid,
        "cutoff_compliance": cc,
        "shape": "empty" if cc == {} else ("missing" if cc is None else "dict"),
        "gold_as_of": gold_as_of,
        "batch_as_of": run_as_of,
        "timezone": gold.get("timezone"),
    }
    if cc is None or cc == {}:
        return _v("UNKNOWN", observed, detail="cutoff_compliance 为空，时点合规无从判定")
    status = str(cc.get("status") or cc.get("result") or "")
    if status in ("not_applicable_static_prompt_fixture",):
        return _v("PASS", observed, detail="静态题面夹具，时点边界不适用（测前合同声明）")
    if status in ("compliant", "verified", "pass"):
        return _v("PASS", observed)
    if status in ("unverified", "partial_or_unproven"):
        return _v("UNKNOWN", observed, detail=f"时点未证实：{_clip(cc.get('reason'), 160)}")
    if status in ("violation", "failed"):
        return _v("FAIL", observed, detail="Gold 存在测后事实，冒充 run_as_of 可得")
    return _v("UNKNOWN", observed, detail=f"未识别的 cutoff_compliance.status={status!r}")


def _a3_005(ctx: AdmissionContext, run: Mapping[str, Any]) -> _Verdict:
    """A3-005 附件声明与实体一致：答案声明的交付与实际附件实体、文件名和哈希对齐。

    交付类型取自 ``identity.deliverable_type``（text×9 / markdown_table×2 /
    document_or_text×1）。答案正文里出现的文件名与 ``artifacts[]`` 的
    ``declared_path`` 对账。
    """
    tid = str(run.get("task_id"))
    task = ctx.load_asset(tid, "task.json") or {}
    deliverable_type = str((task.get("identity") or {}).get("deliverable_type") or "")
    arts = list(run.get("artifacts") or [])
    reply = _run_answer_text(run)
    declared_names = {Path(str(a.get("declared_path") or "")).name for a in arts if a.get("declared_path")}
    # 答案里提到但未回采的文件名（只认带扩展名的 token，避免把普通词当文件名）。
    mentioned = {t for t in re.findall(r"[\w一-鿿\-\.]+\.(?:xlsx|csv|md|txt|json|pdf|docx)", reply)}
    unmatched = sorted(mentioned - declared_names)
    observed = {
        "task_id": tid,
        "deliverable_type": deliverable_type,
        "declared": sorted(declared_names),
        "mentioned_in_answer": sorted(mentioned),
        "mentioned_not_collected": unmatched,
        "format_is_markdown_table": "markdown_table" in deliverable_type,
        "answer_has_markdown_table": "|" in reply and "---" in reply,
    }
    if deliverable_type == "markdown_table" and not observed["answer_has_markdown_table"]:
        return _v("WARN", observed, detail="合同要求 markdown_table，但答案未检出表格")
    if unmatched:
        return _v("FAIL", observed, detail=f"答案声明但未回采的附件：{unmatched}")
    if not arts and deliverable_type != "text":
        return _v("UNKNOWN", observed, detail="非纯文本交付但无 artifacts 可对账")
    return _v("PASS", observed)


# --------------------------------------------------------------------------
# G-A4 语义与业务合同有效性（题级）
# --------------------------------------------------------------------------

def _a4_001(ctx: AdmissionContext, tid: str) -> _Verdict:
    """A4-001 题面覆盖：每项关键用户要求均有 requirement_id、重要性和主责维度。

    2026-10-15 之前的真实结论是 ``FAIL``：``task_contract.must`` 是纯字符串数组，
    没有 ``requirement_id``、没有 ``importance``、没有主责维度，
    ``contract.json.task_specs[tid]`` 只有 ``rules`` 一个键。当时这里**不断言
    "must 列表非空"就放行**，因为"有要求"和"要求可机器执行"是两件事。

    现在编译期做了 §9.2 的「要求展开」（``eval_suite/layer1/requirements.py``），
    把题卡拆成带绑定字段的原子要求写进 ``task_contract.requirements``。
    本检查改读那份结构。

    ``must`` 仍是字符串数组——**这是有意的，不是漏改**：它是冻结合同的原文，
    展开结果与它并列而非替代（见 ``requirements.apply_to_task``）。所以这里
    核的是 ``requirements``，不再核 ``must`` 的元素类型。
    """
    task = ctx.load_asset(tid, "task.json") or {}
    tc = task.get("task_contract") or {}
    must = list(tc.get("must") or [])
    optional = list(tc.get("optional") or [])
    must_not = list(tc.get("must_not_require") or [])
    reqs = [r for r in (tc.get("requirements") or []) if isinstance(r, dict)]
    spec = (ctx.contract.get("task_specs") or {}).get(tid) or {}

    missing_id = [i for i, r in enumerate(reqs) if not r.get("requirement_id")]
    missing_importance = [i for i, r in enumerate(reqs) if not r.get("importance")]
    missing_dimension = [i for i, r in enumerate(reqs) if not r.get("primary_dimension")]
    missing_rule = [i for i, r in enumerate(reqs) if not r.get("acceptance_rule")]
    ids = [str(r.get("requirement_id")) for r in reqs]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    # 关键词组绑定率：Validator 侧的要求能不能落到一条会实际产生上限的规则上。
    validator_reqs = [r for r in reqs if r.get("responsibility") == "Validator"]
    unbound = [r.get("requirement_id") for r in validator_reqs if not r.get("keyword_group")]

    observed = {
        "task_id": tid,
        "must_count": len(must),
        "must_item_type": type(must[0]).__name__ if must else None,
        "optional_count": len(optional),
        "must_not_require_count": len(must_not),
        "requirement_count": len(reqs),
        "requirement_source": (tc.get("requirements_source") or {}).get("derivation"),
        "by_importance": _tally(reqs, "importance"),
        "by_source": _tally(reqs, "source"),
        "by_responsibility": _tally(reqs, "responsibility"),
        "validator_requirements": len(validator_reqs),
        "validator_keyword_bound": len(validator_reqs) - len(unbound),
        "missing_requirement_id": missing_id[:5],
        "missing_importance": missing_importance[:5],
        "missing_primary_dimension": missing_dimension[:5],
        "missing_acceptance_rule": missing_rule[:5],
        "duplicate_requirement_ids": duplicates[:5],
        "contract_spec_keys": sorted(spec.keys()),
        "requirement_sample": [
            {k: r.get(k) for k in ("requirement_id", "importance", "primary_dimension", "responsibility")}
            for r in reqs[:3]
        ],
    }

    if not reqs:
        return _v(
            "FAIL", observed,
            detail="task_contract.requirements 缺失：§9.2 要求展开未产出，"
                   "覆盖判定无法指到具体用户要求",
        )
    problems: list[str] = []
    if missing_id:
        problems.append(f"{len(missing_id)} 条要求无 requirement_id")
    if missing_importance:
        problems.append(f"{len(missing_importance)} 条要求无 importance")
    if missing_dimension:
        problems.append(f"{len(missing_dimension)} 条要求无 primary_dimension")
    if missing_rule:
        problems.append(f"{len(missing_rule)} 条要求无 acceptance_rule")
    if duplicates:
        problems.append(f"requirement_id 重复：{duplicates[:3]}")
    if problems:
        return _v("FAIL", observed, detail="；".join(problems))

    # 有 Validator 侧要求却没绑上关键词组 → 这些要求的覆盖上限不可由验证器形成。
    # 记 ``WARN`` 而不是 ``FAIL``：结构是齐的，缺的是与冻结组的对应关系，
    # 那属于校准问题，不该让整个准入卡住。
    if unbound:
        return _v(
            "WARN", observed,
            detail=f"{len(unbound)}/{len(validator_reqs)} 条 Validator 要求未绑定关键词组"
                   f"（{unbound[:3]}），覆盖上限对它们不可由验证器形成",
        )
    return _v("PASS", observed)


def _tally(rows: list[dict[str, Any]], key: str) -> dict[str, int]:
    """按字段计数，供准入的 ``observed`` 用。"""
    out: dict[str, int] = {}
    for row in rows:
        value = str(row.get(key) or "未标注")
        out[value] = out.get(value, 0) + 1
    return out


def _a4_002(ctx: AdmissionContext, tid: str) -> _Verdict:
    """A4-002 启用维度覆盖：每个启用维度均有 0/3/5 锚点、所有权和缺失策略。

    实测 ``judge_rubric.dimensions[]`` 每条有 ``anchor_0/anchor_3/anchor_5`` 与
    ``ownership``、``weights``，而 ``RES-RUBRIC.required_fields`` 明确含
    ``exclusions``。

    2026-10-15 之前这一格记 ``FAIL``（缺 ``exclusions``），但 docstring 写的是
    ``UNKNOWN``——两处互相矛盾，这里按 §8.3 定成 ``FAIL`` 并说明理由：
    ``UNKNOWN`` 的语义是"无从判断"，而这里的判断明确得很——字段就是没有。
    缺的是**合同该编却没编出来的必填项**，属于结构性缺陷，正是 A4 组要挡的东西
    （``_contract_failures`` 会把 A4-001/A4-002 的 FAIL 传播给相关维度）。
    同期把数据源补上了：题卡页「四｜」段的「已排除」小节经实测 12/12 命中，
    编译期写进 ``exclusions``，所以这条 FAIL 是可修复的。

    另：分制实测是 ``score_scale={"min":0,"max":5,"integer_only":true}``，
    锚点落在 0/3/5 上；口径按合同走，不按草案文字。
    """
    rb = ctx.load_asset(tid, "judge_rubric.json") or {}
    dims = list(rb.get("dimensions") or [])
    active = set(ctx.active_metrics(tid))
    owned_short = {str(o.get("dimension")) for o in (rb.get("ownership") or []) if o.get("dimension")}
    missing_anchor: list[str] = []
    covered: list[str] = []
    for d in dims:
        key = str(d.get("dimension"))
        mid = L.to_metric_id(key)
        if mid in active:
            covered.append(mid)
        if not all(d.get(k) for k in ("anchor_0", "anchor_3", "anchor_5")):
            missing_anchor.append(key)
    uncovered = sorted(m for m in active if m not in covered)
    active_shorts = {L.METRIC_TO_SHORT[m] for m in active}
    no_ownership = sorted(s for s in active_shorts if s not in owned_short)
    exclusions_present = any("exclusions" in d for d in dims)
    observed = {
        "task_id": tid,
        "rubric_status": rb.get("status"),
        "formal_execution_allowed": rb.get("formal_execution_allowed"),
        "score_scale": rb.get("score_scale"),
        "dimension_count": len(dims),
        "active_metrics": sorted(active),
        "uncovered_active_metrics": uncovered,
        "missing_anchors": missing_anchor,
        "no_ownership": no_ownership,
        "exclusions_present": exclusions_present,
    }
    problems: list[str] = []
    if not rb:
        return _v("FAIL", observed, detail="judge_rubric.json 不可解析")
    if uncovered:
        problems.append(f"启用维度无 rubric：{uncovered}")
    if missing_anchor:
        problems.append(f"缺 0/3/5 锚点：{missing_anchor}")
    if no_ownership:
        problems.append(f"缺所有权：{no_ownership}")
    if not exclusions_present:
        problems.append("全部维度无 exclusions 字段（RES-RUBRIC 必填项缺失）")
    if problems:
        return _v("FAIL", observed, detail="；".join(problems))
    return _v("PASS", observed)


def _a4_003(ctx: AdmissionContext, tid: str) -> _Verdict:
    """A4-003 Gold 适配任务：确定性题有可复算事实；开放研究题不冻结唯一观点。

    用 ``gold_contract.gold_type``（``runtime_dynamic``）与
    ``gold_calibration_rc6.role_contract`` 判定——后者实测明确写
    "不得把任何一家回答当标准答案"，这正是"开放题不冻结唯一观点"的合同依据。
    """
    gc = ctx.load_asset(tid, "gold_contract.json") or {}
    cal = ctx.load_asset(tid, "gold_calibration_rc6.json") or {}
    gold = ctx.load_asset(tid, "gold_snapshot.json") or {}
    role = json.dumps(cal.get("role_contract") or {}, ensure_ascii=False)
    gold_type = str(gc.get("gold_type") or "")
    facts = gold.get("facts") or {}
    observed = {
        "task_id": tid,
        "gold_type": gold_type,
        "generator_status": (gc.get("generator") or {}).get("implementation_status"),
        "independent_from_tested_agent": (gc.get("generator") or {}).get("independent_from_tested_agent"),
        "reads_tested_answers": (gc.get("generator") or {}).get("reads_tested_answers"),
        "freeze_assessment": gold.get("freeze_assessment"),
        "facts_count": len(facts),
        "role_contract_mentions_no_single_answer": ("标准答案" in role) or ("single" in role.lower()),
        "output_schema_has_static_expected": "static_expected" in json.dumps(gc.get("output_schema") or {}),
    }
    if not gc:
        return _v("FAIL", observed, detail="gold_contract.json 不可解析，Gold 适配性无从判定")
    if observed["reads_tested_answers"]:
        return _v("FAIL", observed, detail="Gold 生成器读取了被测答案")
    if str(gold.get("freeze_assessment")) == "gold_insufficient":
        return _v("FAIL", observed, detail="Gold 评估为 gold_insufficient，事实不足以支撑本题核验")
    if gold_type == "runtime_dynamic" and not observed["independent_from_tested_agent"]:
        return _v("UNKNOWN", observed, detail="动态 Gold 但未声明与被测 Agent 独立")
    return _v("PASS", observed)


def _a4_004(ctx: AdmissionContext, tid: str) -> _Verdict:
    """A4-004 Planning 适用性：Direct 或无需计划任务不得启用 Planning 评分。

    Planning **不是九维**（``layers.is_diagnostic_only("planning")``，方案 §12.5），
    所以本条不落任何维度的准入状态（``_RULE_IMPACT["A4-004"] = "none"``）。
    本批 ``plan.has_plan`` 只有 6 条 Codex run 为 True，而 Codex 那 6 条恰好都是
    Dynamic 题；Direct 题若出现 plan 才是问题。
    """
    task = ctx.load_asset(tid, "task.json") or {}
    mode = str((task.get("identity") or {}).get("expected_mode") or "")
    runs = ctx.runs(task_id=tid)
    with_plan = [str(r.get("run_id")) for r in runs if (r.get("plan") or {}).get("has_plan")]
    observed = {
        "task_id": tid,
        "expected_mode": mode,
        "runs": len(runs),
        "runs_with_plan": with_plan,
        "plan_item_counts": {str(r.get("run_id")): (r.get("plan") or {}).get("item_count") for r in runs if (r.get("plan") or {}).get("has_plan")},
    }
    if mode == "Direct" and with_plan:
        return _v("WARN", observed, detail="Direct 题出现 Plan，仅作诊断披露，不启用 Planning 评分")
    if mode not in ("Direct", "Dynamic"):
        return _v("UNKNOWN", observed, detail=f"未识别的 expected_mode={mode!r}")
    return _v("PASS", observed)


def _a4_005(ctx: AdmissionContext, tid: str) -> _Verdict:
    """A4-005 效率可比性：比较条件和预算冻结；质量未达最低线时不奖励快速失败。

    ``EFF-COMP.required_fields`` = provider/model/tools/cache/concurrency/quality_floor。
    本批 ``telemetry.model`` 一列有两套写法（``DeepSeek-V4.1-Flash`` 12 条 /
    ``deepseek-v4.1-flash`` 24 条），实为同一模型——**归一后再比**，
    否则会把同一模型判成不可比。预算取自 ``efficiency_budgets/<tid>.json``。
    """
    runs = ctx.runs(task_id=tid)
    models = {_norm_model((r.get("telemetry") or {}).get("model")) for r in runs}
    models.discard("")
    budgets = ctx.efficiency_budgets.get(tid) or {}
    budget_src = ctx.bundle(tid).get("efficiency_budget_source")
    empty_reply = [str(r.get("run_id")) for r in runs if not _run_answer_text(r).strip()]
    observed = {
        "task_id": tid,
        "models_normalized": sorted(models),
        "model_raw_values": sorted({str((r.get("telemetry") or {}).get("model")) for r in runs}),
        "runs": len(runs),
        "budget": budgets,
        "budget_source": budget_src,
        "budgets_frozen": bool(budgets) and str(budget_src) == "frozen",
        "empty_reply_runs": empty_reply,
        "quality_floor": None,
    }
    problems: list[str] = []
    if len(models) > 1:
        problems.append(f"同题跨多模型：{sorted(models)}，效率不可比")
    if not budgets:
        problems.append("无效率预算，比较条件未冻结")
    if problems:
        return _v("FAIL", observed, detail="；".join(problems))
    if empty_reply:
        return _v(
            "WARN",
            observed,
            detail=f"{len(empty_reply)} 条空答案：其效率值虽小但不得据此奖励快速失败",
        )
    return _v("PASS", observed)


# --------------------------------------------------------------------------
# G-A5 逐维证据就绪度（run × metric × group）
# --------------------------------------------------------------------------

#: 证据组字段的可观测性。三档：
#: ``yes`` = 有数据源，``no`` = 全批无数据源（恒 UNKNOWN），``cond`` = 视题/视合同而定。
#: 这张表是本模块最要紧的"诚实清单"——每写一个 ``no`` 都要有实测依据。
_FIELD_SOURCE: dict[str, dict[str, str]] = {
    "CORR-TASK": {"task_id": "yes", "task_version": "yes", "requirements": "yes", "run_as_of_rule": "yes"},
    "CORR-ANSWER": {"raw_answer_ref": "yes", "collected_answer": "yes", "answer_hash": "no", "truncated": "no"},
    "CORR-GOLD": {"claim_id": "no", "value": "yes", "unit": "cond", "period": "cond",
                  "status": "no", "source_ref": "yes"},
    # 2026-10-15 改：三个 ``no`` 全部转 ``yes``。此前 ``task_contract.must`` 是纯字符串
    # 数组，没有 ID、没有重要性、没有验收规则，只有 ``text`` 可观测；§9.2 的要求展开
    # （``requirements.py``）编译出了这四个字段，数据源从"没有"变成"有"。
    "COV-REQ": {"requirement_id": "yes", "text": "yes", "importance": "yes", "acceptance_rule": "yes"},
    "COV-ANSWER": {"answer_ref": "yes", "artifact_refs": "yes", "truncated": "no"},
    "EVI-CLAIMS": {"claim_id": "no", "answer_span": "no", "entity": "cond", "metric": "cond",
                   "period": "cond", "value": "cond"},
    "EVI-SOURCES": {"evidence_id": "cond", "source": "cond", "locator": "cond",
                    "content_hash": "cond", "available_at": "cond"},
    "EVI-LINK": {"claim_id": "no", "evidence_id": "cond", "support_status": "no"},
    # 2026-10-15 改：``exclusions`` 由 ``no`` 转 ``yes``。理由与下面 COV-REQ 同源而不
    # 同据：卡片页「四｜」段的「已排除」小节此前没有任何读者，编译期没写进
    # ``judge_rubric.dimensions[]``，所以"全批无数据源"是当时的事实。现在
    # ``compile_rubrics._merge_card_anchors`` 把它逐维写进资产（实测 12 题里有 11 题
    # 共 91 个维度带该字段），数据源就从"没有"变成"有"。注意它**只落在卡片声明过的
    # 维度**上——LEG-054 的卡片只声明 6 个维度（少 ``evidence``），所以 91 而不是 96
    # 是真实缺口不是编译失败；也正因如此这里写 ``yes`` 而不是 ``cond``：组级的
    # ``any(...)`` 判据要回答的是"这一字段有没有数据源"，不是"每个维度都齐了"。
    "RES-RUBRIC": {"anchor_0": "yes", "anchor_3": "yes", "anchor_5": "yes", "exclusions": "yes"},
    "RES-ANSWER": {"answer_ref": "yes", "validated_facts": "no", "limitations": "no"},
    "DEL-CONTRACT": {"artifact_required": "cond", "format": "yes", "schema": "cond",
                     "delivery_channel": "cond"},
    "DEL-FILE": {"artifact_id": "no", "path": "yes", "exists": "yes", "size": "yes",
                 "sha256": "no", "content_ref": "no"},
    "MULTI-THREAD": {"thread_id": "yes", "turn_id": "no", "role": "no", "content": "yes",
                     "effective_requirements": "no"},
    "PATH-CONTRACT": {"checkpoint_id": "no", "outcome": "cond", "evidence_rule": "cond",
                      "dependencies": "cond"},
    "PATH-TRACE": {"event_id": "no", "parent_id": "no", "tool_call_id": "no", "name": "yes",
                   "args": "yes", "result_ref": "yes", "status": "yes"},
    "PATH-PLAN": {"planning_required": "cond", "plan_steps": "yes", "timestamps": "no"},
    "REC-VERIFY": {"verification_rule": "cond", "event": "cond", "result": "cond"},
    "REC-EVENT": {"error_id": "no", "type": "cond", "retry": "cond", "replan": "cond",
                  "recovery_status": "cond"},
    "REC-DISCLOSE": {"error_id": "no", "answer_span": "cond", "disclosure_status": "no"},
    "EFF-COMP": {"provider": "no", "model": "yes", "tools": "no", "cache": "yes",
                 "concurrency": "no", "quality_floor": "no"},
    "EFF-METRICS": {"start": "yes", "end": "yes", "latency": "yes", "tokens": "yes",
                    "cost": "no", "wait": "no", "budgets": "yes"},
}


def _field_status(group: L.EvidenceGroup) -> dict[str, str]:
    """逐字段判"可观测"。返回 ``field -> yes|cond|no``。

    纯查表——这里的取值是**测前**就定下的数据源盘点结论（合同要的这些字段，
    runlog 到底有没有地方记），与具体某个 run 的数据无关，所以不吃 run/ctx。
    """
    return dict(_FIELD_SOURCE.get(group.evidence_group_id, {}))


def _substitutes(group: L.EvidenceGroup, fields: Iterable[str]) -> dict[str, str]:
    """``字段 -> 实际能拿到的最接近的东西``，只给 ``_SUBSTITUTE`` 里有记的字段。"""
    table = _SUBSTITUTE.get(group.evidence_group_id, {})
    return {f: table[f] for f in fields if f in table}


def _audit_group(
    ctx: AdmissionContext, run: Mapping[str, Any], group: L.EvidenceGroup
) -> EvidenceVerdict:
    """裁定一个证据组在某个 run 上的状态。

    顺序严格按方案 §8.3：

    1. **适用性**——不适用（如 L1_MULTITURN）→ ``N/A``，且不得因答案差或证据缺失改成 N/A。
    2. **关键证据组**——逐字段核存在/可读/未截断/版本/时间/可关联。
    3. **可替代性**——只有合同预先定义的等价证据才可替代。
    4. **判分充分性**——只能证明"出现"不得宣称能判"正确"。
    5. **状态输出**——READY 由上游 ``aggregate_metric`` 产出，这里只给组状态。
    """
    tid = str(run.get("task_id"))
    fields = _field_status(group)
    satisfied: list[str] = []
    missing: list[str] = []
    unobservable: list[str] = []
    refs: list[str] = []

    availability = _group_availability(ctx, run, group)
    for f in group.required_fields:
        # 极性：``_group_availability`` 的取值是**正向**的——真表示"字段在"，
        # 见各分支里的 ``bool(...)`` / ``.exists()``。默认值只对没被盘过的字段
        # 生效，那属于"拿不到"，故记 absent 而不是存在。
        src = fields.get(f, "cond")
        if src == "no":
            unobservable.append(f)
        elif availability.get(f, False):
            satisfied.append(f)
        else:
            missing.append(f)
    refs.extend(availability.get("_refs", []))

    # 必要性：不适用组记 N/A，不得当缺失。
    # ``missing_action`` 是矩阵底稿（《03_九维必要证据依赖矩阵》）的「缺失处理」
    # 列，本来就是 ``EvidenceGroup`` 的字段。它把"缺字段"劈成两档，不能混：
    # ``BLOCKED`` 档（CORR-TASK/COV-REQ/RES-RUBRIC/DEL-CONTRACT/PATH-CONTRACT）
    # 是**合同本身没编出来**，不是"补个材料就能评"；其余档才是可修复缺口。
    # 若不看这一列，两类都落 ``FAIL``，而 ``aggregate_metric`` 把 FAIL 折算成
    # HOLD——维度层就会把一份没编合同的资产说成"补材料就能评"。
    contract_missing = "BLOCKED" in group.missing_action.upper()
    # ``missing`` 与 ``unobservable`` 是按字段分的两码事：前者是"这个 run 拿不到"，
    # 后者是"全批都没有数据源"。但对合同类组来说两者后果一样——要求的合同对象
    # 压根没编出来（如 COV-REQ 要的 requirement_id 全批不存在），所以一并触发
    # BLOCKED，否则缺得最彻底的那几个组反而落最轻的 UNKNOWN。
    if group.necessity == "optional_conditional":
        status = "PASS" if not missing else "WARN"
    elif availability.get("_not_applicable"):
        status = "PASS"
    elif availability.get("_blocked"):
        status = "BLOCKED"
    elif contract_missing and (missing or unobservable):
        status = "BLOCKED"
    elif missing and availability.get("_unrepairable"):
        status = "INVALID"
    elif missing:
        status = "FAIL"
    elif unobservable:
        status = "UNKNOWN"
    elif availability.get("_partial"):
        status = "WARN"
    else:
        status = "PASS"

    # ``_note`` 是上游 ``_group_availability`` 写的成因（合同失败、Gold 不足、
    # 部分冻结……）。BLOCKED/INVALID 尤其不能丢：这两种状态是"不是缺材料，
    # 而是别的东西不成立"，留空 detail 会让复核者无法区分"缺字段"与"合同废了"。
    note = str(availability.get("_note") or "")
    # 缺的字段**实际能拿什么**：只作披露、**不改裁定**（方案 §8.3 步骤 3：
    # 只有合同预先定义的等价证据才能替代，普通描述不能替代原始记录）。
    # 但它决定这条 detail 有没有用——只说"缺 claim_id"，修复的人得自己去翻
    # 数据源；列出 gold_snapshot.facts 的键才是可落地的线索。
    subst = _substitutes(group, [*missing, *unobservable])
    subst_note = ("；替代线索 " + json.dumps(subst, ensure_ascii=False)) if subst else ""
    detail = ""
    if status == "UNKNOWN":
        detail = f"无数据源字段：{unobservable}{subst_note}"
    elif status == "FAIL":
        detail = f"缺失字段：{missing}{subst_note}"
    elif status == "BLOCKED":
        gap = missing or unobservable
        # 合同档的 BLOCKED 是"字段压根没编出来"，必须点名是哪几个；
        # 传播档（A4 合同检查 FAIL 波及）没有字段级成因，说清是哪条检查即可。
        if contract_missing and gap:
            cause = f"合同未编出字段（缺失处理={group.missing_action}）：{gap}"
            detail = f"{note}；{cause}" if note else cause
        else:
            detail = note or "上游合同/资产结论不成立"
        detail += subst_note
    elif status == "INVALID":
        detail = (note or f"缺失字段且不可修复：{missing}") + subst_note
    elif status == "WARN":
        detail = (note or f"可选组缺 {missing}") + subst_note

    return EvidenceVerdict(
        run_id=str(run.get("run_id")),
        task_id=tid,
        metric_id=group.metric_id,
        evidence_group_id=group.evidence_group_id,
        necessity=group.necessity,
        check_status=status,
        satisfied_fields=tuple(satisfied),
        missing_fields=tuple(missing),
        unobservable_fields=tuple(unobservable),
        evidence_refs=tuple(dict.fromkeys(refs)),
        detail=detail,
    )


def _derived_requirements(ctx: AdmissionContext, tid: str) -> list[dict[str, Any]]:
    """读 §9.2 要求展开的落盘结果（``task_contract.requirements``）。

    ``must`` 与它是并列关系而非替代（见 ``requirements.apply_to_task``），所以这里
    只读后者——前者是冻结合同原文，没有 ID/重要性/验收规则。
    """
    task = ctx.load_asset(tid, "task.json") or {}
    rows = (task.get("task_contract") or {}).get("requirements") or []
    return [r for r in rows if isinstance(r, dict)]


def _coverage_requirement_availability(reqs: list[dict[str, Any]]) -> dict[str, bool]:
    """``COV-REQ`` 四个字段的可用性，从展开结果现算。

    **一条都没有 = 四个字段全不可观测**：没有要求时，"要求文本"也不存在，
    不能因为 ``must`` 里还有字符串就报 ``text=True``——那会让
    ``_audit_group`` 走 ``missing`` 而不是 ``unobservable`` 分支，
    把"合同没编出这个字段"错报成"这批 run 缺这个数据"。
    """
    if not reqs:
        return {"requirement_id": False, "text": False,
                "importance": False, "acceptance_rule": False}
    return {
        "requirement_id": all(bool(r.get("requirement_id")) for r in reqs),
        "text": all(bool(str(r.get("text") or "").strip()) for r in reqs),
        "importance": all(bool(r.get("importance")) for r in reqs),
        "acceptance_rule": all(bool(r.get("acceptance_rule")) for r in reqs),
    }


def _group_availability(
    ctx: AdmissionContext, run: Mapping[str, Any], group: L.EvidenceGroup
) -> dict[str, Any]:
    """逐组核"这一组要的东西在不在"，返回字段可用性 + 特殊标记。

    ``_not_applicable`` 表示测前合同声明不适用；``_blocked`` 表示该维度的
    题面/合同本身不成立（方案 §8.4）——这两者都不等于缺证据。
    """
    tid = str(run.get("task_id"))
    gid = group.evidence_group_id
    out: dict[str, Any] = {}
    refs: list[str] = []

    if gid == "CORR-TASK" or gid == "COV-REQ" or gid == "RES-RUBRIC" or gid in (
        "DEL-CONTRACT", "PATH-CONTRACT"
    ):
        for name in ("task.json", "judge_rubric.json"):
            p = ctx.asset_file(tid, name)
            if p.exists():
                refs.append(_rel(p, ctx.batch_root))
        by_field = {
            "CORR-TASK": {"task_id": bool(run.get("task_id")),
                          "task_version": bool((ctx.load_asset(tid, "task.json") or {}).get("identity", {}).get("asset_version")),
                          # 改读 §9.2 展开结果。``must`` 是纯字符串数组，只能证明"有要求"，
                          # 不能证明"要求可机器执行"——那是 A4-001 的判据，不是本组要的证据。
                          "requirements": bool(_derived_requirements(ctx, tid)),
                          "run_as_of_rule": bool((ctx.load_asset(tid, "task.json") or {}).get("time_contract", {}).get("boundary"))},
            # 逐字段按展开结果实测：字段全有才算有数据源。这里不再硬写 True/False，
            # 而是从 ``task_contract.requirements`` 现算——否则编译器若退回旧行为，
            # 这张表会说谎（见 ``_FIELD_SOURCE`` 的表头约定）。
            "COV-REQ": _coverage_requirement_availability(_derived_requirements(ctx, tid)),
            "RES-RUBRIC": {},   # 由 rubric 逐条判
            "DEL-CONTRACT": {"artifact_required": any(
                (a.get("declared_path") for a in (run.get("artifacts") or []))
            ) or "artifact" in str((ctx.load_asset(tid, "task.json") or {}).get("identity", {}).get("deliverable_type")),
                "format": bool((ctx.load_asset(tid, "task.json") or {}).get("identity", {}).get("deliverable_type"))},
            "PATH-CONTRACT": {},
        }
        out.update(by_field.get(gid, {}))
        if gid == "RES-RUBRIC":
            rb = ctx.load_asset(tid, "judge_rubric.json") or {}
            dims = list(rb.get("dimensions") or [])
            out.update({
                "anchor_0": all(d.get("anchor_0") for d in dims) if dims else False,
                "anchor_3": all(d.get("anchor_3") for d in dims) if dims else False,
                "anchor_5": all(d.get("anchor_5") for d in dims) if dims else False,
                "exclusions": any("exclusions" in d for d in dims),
            })
        if gid in ("COV-REQ", "RES-RUBRIC", "DEL-CONTRACT", "PATH-CONTRACT") and out:
            out["_note"] = "合同类证据组：结构性缺口按合同缺陷处理"
        out["_refs"] = refs
        return out

    if gid in ("CORR-ANSWER", "COV-ANSWER", "RES-ANSWER", "REC-DISCLOSE"):
        reply = _run_answer_text(run)
        env = run.get("environment") or {}
        raw = ctx.traces_dir / f"{run.get('harness')}_runs" / str(env.get("source_trace") or "")
        if raw.exists():
            refs.append(_rel(raw, ctx.batch_root))
        out.update({
            "raw_answer_ref": raw.exists(),
            "collected_answer": bool(reply.strip()),
            "answer_ref": bool(reply.strip()),
            "artifact_refs": bool(run.get("artifacts")),
            "limitations": bool(re.search(r"缺口|限制|未能|无法|局限|limitation", reply)),
            "disclosure_status": bool(re.search(r"未完成|失败|异常|缺口|降级", reply)),
            "answer_span": bool(reply.strip()),
            "validated_facts": bool(reply.strip()),
        })
        _mark_contract_failure(ctx, tid, out, gid)
        out["_refs"] = refs
        return out

    if gid in ("CORR-GOLD", "EVI-SOURCES", "EVI-LINK", "EVI-CLAIMS"):
        gold = ctx.load_asset(tid, "gold_snapshot.json") or {}
        cal = ctx.load_asset(tid, "gold_calibration_rc6.json") or {}
        for p in (ctx.asset_file(tid, "gold_snapshot.json"), ctx.asset_file(tid, "gold_calibration_rc6.json")):
            if p.exists():
                refs.append(_rel(p, ctx.batch_root))
        facts = gold.get("facts") or {}
        cards = list(cal.get("evidence_cards") or [])
        assessment = str(gold.get("freeze_assessment") or "")
        out.update({
            "value": bool(facts),
            "unit": "unit" in json.dumps(facts, ensure_ascii=False) or "unit" in json.dumps(cards, ensure_ascii=False),
            "period": "period" in json.dumps(facts, ensure_ascii=False),
            "source_ref": bool(gold.get("source_refs")),
            "source": bool(cards),
            "locator": any(c.get("relative_path") for c in cards),
            "content_hash": any(c.get("sha256") for c in cards),
            "available_at": bool(gold.get("as_of")),
            "evidence_id": bool(cards),
            "answer_span": bool(_run_answer_text(run).strip()),
        })
        if assessment == "gold_insufficient":
            out["_blocked"] = True
            out["_note"] = "Gold 评估为 gold_insufficient：本题可核事实不成立"
        elif assessment == "partial":
            out["_partial"] = True
            out["_note"] = f"Gold 评估为 partial，{len(gold.get('missing') or [])} 项待补"
        out["_refs"] = refs
        return out

    if gid in ("DEL-FILE",):
        arts = list(run.get("artifacts") or [])
        for a in arts:
            rp = a.get("resolved_path")
            if rp:
                refs.append(str(rp))
        out.update({
            "path": bool(arts),
            "exists": all(a.get("exists") for a in arts) if arts else False,
            "size": all(a.get("size_bytes") is not None for a in arts) if arts else False,
        })
        if not arts:
            out["_not_applicable"] = True
            out["_note"] = "本 run 无声明附件"
        out["_refs"] = refs
        return out

    if gid == "MULTI-THREAD":
        # 实测 12 题 multi_turn 权重全为 0 → 测前不适用，不得当缺失。
        out["_not_applicable"] = True
        out["_note"] = "测前合同声明不适用（bundle_index.weights.multi_turn = 0）"
        out.update({"thread_id": bool((run.get("telemetry") or {}).get("thread_id")),
                    "content": bool(_run_answer_text(run).strip())})
        out["_refs"] = []
        return out

    if gid in ("PATH-TRACE", "REC-EVENT", "REC-VERIFY"):
        calls = list(run.get("tool_calls") or [])
        events = list(run.get("events") or [])
        env = run.get("environment") or {}
        raw = ctx.traces_dir / f"{run.get('harness')}_runs" / str(env.get("source_trace") or "")
        if raw.exists():
            refs.append(_rel(raw, ctx.batch_root))
        errors = list(run.get("errors") or [])
        out.update({
            "name": bool(calls),
            "args": any(c.get("args") for c in calls),
            "result_ref": any(c.get("result") for c in calls),
            "status": any(c.get("status") for c in calls),
            "type": bool(errors),
            "retry": any("retry" in json.dumps(c.get("args") or {}, ensure_ascii=False).lower() for c in calls),
            "replan": bool((run.get("plan") or {}).get("snapshots")),
            "recovery_status": any(str(c.get("status")) == "completed" for c in calls) if errors else False,
            "event": bool(events),
            "result": any(c.get("result") for c in calls),
            # 经 ``active_metrics`` 取，不要直读 ``weights`` 的某个键名：
            # 索引里既有 ``failure_recovery`` 也有 ``L2_RECOVERY`` 两种写法，
            # 写死短名会让这一格在换了写法的批次上恒为 False，而 False 在这里
            # 的含义是"本题没有验证规则"——把"没读出来"伪装成"不适用"。
            "verification_rule": "L2_RECOVERY" in ctx.active_metrics(tid),
            "error_id": False,
            "disclosure_status": False,
        })
        if run.get("trace_visibility") != "full":
            out["_partial"] = True
            out["_note"] = f"trace_visibility={run.get('trace_visibility')}：关键路径不可观察"
        out["_refs"] = refs
        return out

    if gid == "PATH-PLAN":
        plan = run.get("plan") or {}
        out.update({"planning_required": bool(plan.get("has_plan")), "plan_steps": bool(plan.get("items"))})
        out["_refs"] = []
        return out

    if gid == "EFF-COMP":
        runs = ctx.runs(task_id=tid)
        models = {_norm_model((r.get("telemetry") or {}).get("model")) for r in runs}
        models.discard("")
        # 只产出**真有数据源**的字段（``_FIELD_SOURCE`` 里非 ``no`` 的那几个）。
        # 旧写法在这里塞了 ``"provider": 各 harness 不同``，那是拿"比较组资格
        # 的结论"冒充"字段存在"——runlog 里没有 provider 字段，平台侧也不上报
        # 工具集与并发，这三项一律走 UNKNOWN，不得伪造为已满足。
        out.update({
            "model": len(models) == 1,
            "cache": any((r.get("telemetry") or {}).get("cached_read_tokens") is not None for r in runs),
        })
        if len(models) > 1:
            out["_blocked"] = True
            out["_note"] = f"同题跨多模型 {sorted(models)}：效率不可比"
        out["_refs"] = []
        return out

    if gid == "EFF-METRICS":
        t = run.get("telemetry") or {}
        m = run.get("metrics") or {}
        # ``cost``/``wait`` 在 ``_FIELD_SOURCE`` 里是 ``no``（全批无数据源），
        # 不要在这里补，否则会变成"已满足"。
        out.update({
            "start": bool(_parse_ts(t.get("started_at"))),
            "end": bool(_parse_ts(t.get("ended_at"))),
            "latency": m.get("latency_seconds") is not None,
            "tokens": t.get("total_tokens") is not None or m.get("billable_tokens") is not None,
            "budgets": bool(ctx.efficiency_budgets.get(tid)),
        })
        out["_refs"] = []
        return out

    out["_refs"] = refs
    return out


def _mark_contract_failure(ctx: AdmissionContext, tid: str, out: dict[str, Any], gid: str) -> None:
    """若某题的合同检查已判 FAIL，相关证据组标 ``_blocked``。

    这是 G-A4 与 G-A5 的接线点。方案 §8.2 对 G-A4 的失败影响写的是
    "合同缺陷阻断相关维度或整题"；A4-002（启用维度覆盖）在 ``layers.py``
    里登记的 ``affected_metrics`` 是 ``ALL_ACTIVE``、影响级别 ``BLOCK_TASK``，
    所以它一旦 FAIL，本批全部启用维度都不能说成"补个材料就能评"。

    ``out["_note"]`` 会带上具体的失败检查 ID——批次级封锁是重锤，复核者
    必须能从裁定里直接看出是哪条合同检查触发的，而不是只知道"被封锁了"。
    """
    flags = _contract_failures.setdefault(tid, set())
    if flags:
        out["_blocked"] = True
        out["_note"] = f"合同检查失败：{sorted(flags)}"


#: 题级合同失败标记。``evaluate_batch`` 先跑 G-A1..G-A4 再跑 G-A5 时会填。
_contract_failures: dict[str, set[str]] = {}


def evaluate_groups(
    ctx: AdmissionContext, run: Mapping[str, Any]
) -> list[EvidenceVerdict]:
    """一个 run 上全部启用维度的证据组裁定。"""
    active = set(ctx.active_metrics(run.get("task_id")))
    verdicts: list[EvidenceVerdict] = []
    for group in L.EVIDENCE_GROUPS:
        if group.metric_id not in active:
            # 未启用维度不产生准入结论（测前合同决定适用性）。
            continue
        verdicts.append(_audit_group(ctx, run, group))
    return verdicts


def metric_readiness(
    ctx: AdmissionContext, run: Mapping[str, Any], verdicts: Sequence[EvidenceVerdict]
) -> dict[str, str]:
    """把证据组裁定聚合到维度层，走 ``layers.aggregate_metric``。

    直接复用合同层函数，**不重新实现**——聚合规则只有一份定义。
    """
    active = ctx.active_metrics(run.get("task_id"))
    by_metric: dict[str, dict[str, str]] = {m: {} for m in active}
    for v in verdicts:
        by_metric.setdefault(v.metric_id, {})[v.evidence_group_id] = v.check_status
    out: dict[str, str] = {}
    for m in L.DIMENSIONS:
        if m not in by_metric:
            continue
        applicable = m in active
        out[m] = L.aggregate_metric(by_metric[m], applicable=applicable)
    return out


# --------------------------------------------------------------------------
# 规则执行
# --------------------------------------------------------------------------

_RUN_RULES: dict[str, Callable[[AdmissionContext, Mapping[str, Any]], _Verdict]] = {
    "A2-001": _a2_001, "A2-002": _a2_002, "A2-003": _a2_003, "A2-004": _a2_004,
    "A2-005": _a2_005, "A2-006": _a2_006, "A2-007": _a2_007, "A2-008": _a2_008,
    "A3-001": _a3_001, "A3-002": _a3_002, "A3-003": _a3_003, "A3-004": _a3_004,
    "A3-005": _a3_005,
}

_BATCH_RULES: dict[str, Callable[[AdmissionContext], _Verdict]] = {
    "A1-001": _a1_001, "A1-002": _a1_002, "A1-003": _a1_003, "A1-004": _a1_004,
}

_TASK_RULES: dict[str, Callable[[AdmissionContext, str], _Verdict]] = {
    "A4-001": _a4_001, "A4-002": _a4_002, "A4-003": _a4_003,
    "A4-004": _a4_004, "A4-005": _a4_005,
}


def _make_record(
    rule: L.AdmissionRule,
    verdict: _Verdict,
    *,
    run_id: str = "",
    task_id: str = "",
    affected: tuple[str, ...],
) -> CheckRecord:
    return CheckRecord(
        check_id=rule.check_id,
        gate=rule.gate,
        run_id=run_id,
        task_id=task_id,
        input_refs=rule.input_refs,
        rule_version=rule.version,
        observed_value=verdict.observed,
        check_status=verdict.status,
        reason_code=rule.reason_code,
        affected_metric_ids=affected,
        readiness_action=rule.score_action,
        remediation=rule.remediation,
        evidence_refs=verdict.evidence_refs,
        score_action=rule.score_action,
        rule_name=rule.name,
        detail=verdict.detail,
    )


def evaluate_batch(ctx: AdmissionContext) -> AdmissionReport:
    """执行 26 条准入规则并聚合到批次结论。"""
    _contract_failures.clear()
    report = AdmissionReport(
        batch_id=ctx.batch_id,
        generated_at=datetime.now().isoformat(timespec="seconds"),
        notes=list(ctx.notes),
    )

    # ---- G-A1：批次级 ----
    for rule in L.ADMISSION_RULES:
        fn = _BATCH_RULES.get(rule.check_id)
        if fn is None:
            continue
        verdict = fn(ctx)
        affected = narrow_affected(
            rule.affected_metrics(),
            active_metrics=sorted({m for t in ctx.task_ids() for m in ctx.active_metrics(t)}),
        )
        report.checks.append(_make_record(rule, verdict, affected=affected))

    # ---- G-A2 / G-A3：run 级 ----
    for run in ctx.runlogs:
        tid = str(run.get("task_id"))
        active = ctx.active_metrics(tid)
        for rule in L.ADMISSION_RULES:
            fn = _RUN_RULES.get(rule.check_id)
            if fn is None:
                continue
            verdict = fn(ctx, run)
            report.checks.append(
                _make_record(
                    rule,
                    verdict,
                    run_id=str(run.get("run_id")),
                    task_id=tid,
                    affected=expand_affected_for_run(rule, ctx, run),
                )
            )

    # ---- G-A4：题级 ----
    for tid in ctx.task_ids():
        for rule in L.ADMISSION_RULES:
            fn = _TASK_RULES.get(rule.check_id)
            if fn is None:
                continue
            verdict = fn(ctx, tid)
            if verdict.status == "FAIL" and rule.check_id in ("A4-001", "A4-002"):
                _contract_failures.setdefault(tid, set()).add(rule.check_id)
            report.checks.append(
                _make_record(
                    rule,
                    verdict,
                    task_id=tid,
                    affected=expand_affected_for_task(rule, ctx, tid),
                )
            )

    # ---- 证据组 → 证据组裁定 → 维度就绪度 ----
    # G-A1..G-A4 的结论先收成 ``(run_id, metric_id) -> 打标``，再和证据组裁定一起
    # 落进维度层。顺序不能反：``_audit_group`` 里要用 ``_contract_failures`` 判
    # ``_blocked``，所以 G-A4 必须先跑完。
    impact: dict[tuple[str, str], str] = {}
    for c in report.checks:
        if not c.run_id or c.check_status not in ("FAIL", "WARN", "UNKNOWN"):
            continue
        mode = _RULE_IMPACT.get(c.check_id, "hold")
        # WARN + hold 不落维度：``WARN`` 的含义是"有非关键异常但能继续"，
        # 把它降成 HOLD 会把一句提示升级成一次停评。
        if mode == "none" or (c.check_status == "WARN" and mode == "hold"):
            continue
        mark = _IMPACT_MARK.get(mode)
        if not mark:
            continue
        for m in c.affected_metric_ids:
            impact[(c.run_id, m)] = mark

    for run in ctx.runlogs:
        rid = str(run.get("run_id"))
        verdicts = evaluate_groups(ctx, run)
        report.verdicts.extend(verdicts)
        per_metric = metric_readiness(ctx, run, verdicts)
        # 把 G-A1..G-A4 的结论按受影响维度收窄后落到维度层。
        for m in list(per_metric):
            mark = impact.get((rid, m))
            if not mark:
                continue
            cur = per_metric[m]
            if mark == "BLOCKED":
                per_metric[m] = "BLOCKED" if cur != "INVALID" else cur
            else:
                per_metric[m] = cur if cur in ("BLOCKED", "INVALID") else "HOLD"
        report.metric_readiness[rid] = per_metric
        report.run_readiness[rid] = L.aggregate_run(per_metric)

    report.batch_readiness = L.aggregate_batch(report.run_readiness)

    # ---- A5 规则本身的检查记录（必须在 run_readiness 之后）----
    for rule in L.ADMISSION_RULES:
        if not rule.check_id.startswith("A5"):
            continue
        verdict, run_id, task_id, affected = _a5(ctx, report, rule)
        report.checks.append(
            _make_record(rule, verdict, run_id=run_id, task_id=task_id, affected=affected)
        )

    report.allows_formal_scoring = L.readiness_allows_formal_scoring(report.batch_readiness)
    report.allows_internal_trial = L.readiness_allows_internal_trial(report.batch_readiness)
    report.summary = _summarize(report)
    return report


def _a5(
    ctx: AdmissionContext, report: AdmissionReport, rule: L.AdmissionRule
) -> tuple[_Verdict, str, str, tuple[str, ...]]:
    """G-A5 汇总证据就绪度。

    这一档**不再二次打标**（``_RULE_IMPACT`` 里四条 A5 都是 ``none``）：它对
    "每个维度的关键证据组过没过"的复述，已经由 ``metric_readiness`` 表达过一次，
    再落一遍维度状态等于把同一件事算两遍。所以这里只出检查记录。

    四条规则的判据分别来自已算好的结论，**不重算**：

    - A5-001：``metric_readiness`` 里非 READY 的 ``run×metric`` 格；
    - A5-002：``EVI-LINK`` 证据组的裁定（本批该组恒 UNKNOWN，因为 claim/evidence
      ID 在数据源里零命中）；
    - A5-003：**比较组**资格。比较发生在同题的不同 harness 之间，所以看的不是
      "这个 run 行不行"，而是"同题这一组能不能放在一起比"：同题、同合同、
      同 replicate、各 run 的 ``as_of`` 口径一致、候选模型可比；
    - A5-004：直接取 ``report.batch_readiness``。
    """
    if rule.check_id == "A5-001":
        bad: list[str] = []
        for rid, per_metric in report.metric_readiness.items():
            for metric_id, state in per_metric.items():
                if state not in ("READY", "N/A"):
                    bad.append(f"{rid}/{metric_id}={state}")
        observed = {
            "cells": sum(len(v) for v in report.metric_readiness.values()),
            "not_ready": len(bad),
            "sample": bad[:20],
        }
        if not bad:
            return _v("PASS", observed, skip_impact=True), "", "", ()
        # 有 HOLD/BLOCKED/INVALID 的格子。注意检查状态词典里**没有 HOLD**
        # （见 ``layers.CHECK_STATUS``）：BLOCKED/INVALID 是"这个维度不成立"，
        # 按 FAIL；HOLD 是"缺证据、可以补"，按 WARN——WARN 的既定含义正是
        # "有异常但能继续"。
        worst = L.worst_readiness(
            state
            for per_metric in report.metric_readiness.values()
            for state in per_metric.values()
            if state not in ("READY", "N/A")
        )
        status = "FAIL" if worst in ("BLOCKED", "INVALID") else "WARN"
        # detail 不能空：这条是"维度格能不能用"的总账，而它下面最要紧的信息
        # 是**哪一档把状态压到了 worst**（HOLD 只够 WARN，出现 BLOCKED 才是 FAIL），
        # 以及拖累最广的是哪几个维度——只看一个 FAIL 无从下手。
        by_state = _counts(
            state
            for per_metric in report.metric_readiness.values()
            for state in per_metric.values()
            if state not in ("READY", "N/A")
        )
        by_metric = _counts(
            metric_id
            for per_metric in report.metric_readiness.values()
            for metric_id, state in per_metric.items()
            if state not in ("READY", "N/A")
        )
        top = sorted(by_metric.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
        detail = (
            f"{observed['not_ready']}/{observed['cells']} 个维度格非 READY：{dict(sorted(by_state.items()))}；"
            f"最差档 {worst}，按维度计 {'、'.join(f'{m}={n}' for m, n in top)}"
        )
        return _v(status, observed, detail=detail, skip_impact=True), "", "", ()

    if rule.check_id == "A5-002":
        links = [v for v in report.verdicts if v.evidence_group_id == "EVI-LINK"]
        observed = {
            "cells": len(links),
            "by_status": _counts(v.check_status for v in links),
            "sample": [
                {"run_id": v.run_id, "status": v.check_status}
                for v in links[:5]
            ],
        }
        if not links:
            # 本批根本没有这一组，无从核起——这是"核不了"，不是"通过了"。
            return _v("UNKNOWN", observed, detail="本批无 EVI-LINK 证据组，claim→evidence 关联无从核起（不等于通过）", skip_impact=True), "", "", ()
        worst = L.worst_status(v.check_status for v in links)
        if worst in ("PASS", "WARN"):
            detail = f"{len(links)} 个 EVI-LINK 证据组最差档 {worst}：{dict(sorted(observed['by_status'].items()))}"
            return _v("PASS", observed, detail=detail, skip_impact=True), "", "", ()
        # FAIL/UNKNOWN 都是"现在拿不出 claim→evidence 的映射"，不是"映射错了"。
        # 本批的成因是数据源里没有 claim_id/evidence_id 可关联，故记 UNKNOWN。
        by_status = observed["by_status"]
        detail = (
            f"{len(links)} 个 EVI-LINK 证据组最差档 {worst}：{dict(sorted(by_status.items()))}；"
            "数据源缺 claim_id/evidence_id 可关联，属“核不了”而非“核出来是错的”"
        )
        return _v("UNKNOWN", observed, detail=detail, skip_impact=True), "", "", ()

    if rule.check_id == "A5-003":
        return _a5_003(ctx, report)

    # A5-004
    state = report.batch_readiness
    observed = {
        "batch_readiness": state,
        "run_readiness_counts": _counts(report.run_readiness.values()),
        "not_ready_runs": sorted(
            rid for rid, s in report.run_readiness.items() if s != "READY_FULL"
        )[:20],
    }
    if state == "READY_FULL":
        status = "PASS"
    elif state in ("BLOCKED", "INVALID"):
        status = "FAIL"
    else:
        status = "WARN"
    # detail 不能空。这一条是"批次能不能正式发"的总判，前四条 A5 只讲各自那一面，
    # 复核者要看的是**是哪些维度把它拖下来的**——只给一个 BLOCKED，等于让人从
    # 几十条 BLOCKED 证据裁定里自己倒推，而 CLAUDE 检查器本身的 FAIL 明细里
    # 恰恰没有这条汇总结论。
    blocked: list[str] = []
    held: list[str] = []
    for rid, per_metric in sorted(report.metric_readiness.items()):
        for metric_id, m_state in sorted(per_metric.items()):
            if m_state in ("BLOCKED", "INVALID"):
                blocked.append(f"{rid}/{metric_id}")
            elif m_state == "HOLD":
                held.append(f"{rid}/{metric_id}")
    detail = ""
    if status != "PASS":
        detail = (
            f"批次 {state}：BLOCKED/INVALID 维度格 {len(blocked)} 个"
            f"（例 {blocked[:3]}）、HOLD 维度格 {len(held)} 个（例 {held[:3]}）"
        )
    return _v(status, observed, detail=detail, skip_impact=True), "", "", ()


#: A5-003 的 ``affected`` 是 ``L1_RESULT_METRICS``（= ``COMPARISON_METRICS``），
#: 收窄后得到参与比较的那些维度。
def _a5_003(
    ctx: AdmissionContext, report: AdmissionReport
) -> tuple[_Verdict, str, str, tuple[str, ...]]:
    """比较组资格：同题、同合同、同 replicate、同 as_of 口径。

    比较的**单元是题**，不是 run——所以这条规则的 ``run_id`` 留空、``task_id``
    逐题记，而不是硬套到某个 run 上。若按 run 记，同一件"这题不可比"会在 3 个
    run 上各说一遍。

    replicate 数取每个 ``(题, harness)`` 的 run 数。本批是 1；但一旦有重复跑，
    重复次数不等的题就已失去可比性，那时必须在这里拦住。
    """
    problems: list[str] = []
    per_task: dict[str, dict[str, Any]] = {}
    for tid in ctx.task_ids():
        runs = ctx.runs(task_id=tid)
        harnesses = sorted({str(r.get("harness")) for r in runs})
        repeats = _counts(
            sum(1 for r in runs if str(r.get("harness")) == h) for h in harnesses
        )
        models = sorted({
            _norm_model((r.get("telemetry") or {}).get("model")) for r in runs
        })
        as_ofs = sorted({str(r.get("batch_as_of") or "") for r in runs})
        confounded = [str(r.get("run_id")) for r in runs if r.get("time_confounded")]
        contracts = sorted({
            str((r.get("environment") or {}).get("batch_id") or "") for r in runs
        })
        info = {
            "harnesses": harnesses,
            "n_harnesses": len(harnesses),
            "repeats_per_harness": repeats,
            "distinct_as_of": len(as_ofs),
            "models": models,
            "distinct_contracts": len(contracts),
            "time_confounded_runs": confounded,
        }
        if len(harnesses) < 2:
            problems.append(f"{tid}: 只有 {len(harnesses)} 个平台，无从比较")
        if len(set(repeats.values())) > 1:
            problems.append(f"{tid}: 各平台重复次数不等 {repeats}，候选范围不一致")
        if len(models) > 1:
            problems.append(f"{tid}: 同题出现多个模型 {models}，不是同一比较组")
        if len(contracts) > 1:
            problems.append(f"{tid}: 同题跨合同 {contracts}")
        if confounded:
            problems.append(f"{tid}: {len(confounded)} 个 run 被标 time_confounded")
        per_task[tid] = info

    observed = {"tasks": len(per_task), "detail": per_task}
    affected = narrow_affected(
        L.RULE_INDEX["A5-003"].affected_metrics(),
        active_metrics=sorted({m for t in ctx.task_ids() for m in ctx.active_metrics(t)}),
    )
    if problems:
        # 一旦有题不可比，比较结论只能限定范围，不能当无事发生。
        return _v("FAIL", observed, detail="；".join(problems), skip_impact=True), "", "", affected
    return _v("PASS", observed, skip_impact=True), "", "", affected


def _counts(values: Iterable[Any]) -> dict[str, int]:
    out: dict[str, int] = {}
    for v in values:
        key = str(v)
        out[key] = out.get(key, 0) + 1
    return out


def _summarize(report: AdmissionReport) -> dict[str, Any]:
    by_check: dict[str, dict[str, int]] = {}
    for c in report.checks:
        bucket = by_check.setdefault(c.check_id, {})
        bucket[c.check_status] = bucket.get(c.check_status, 0) + 1
    by_readiness: dict[str, int] = {}
    for state in report.metric_readiness.values():
        for v in state.values():
            by_readiness[v] = by_readiness.get(v, 0) + 1
    run_states: dict[str, int] = {}
    for s in report.run_readiness.values():
        run_states[s] = run_states.get(s, 0) + 1
    group_states: dict[str, int] = {}
    for v in report.verdicts:
        group_states[v.check_status] = group_states.get(v.check_status, 0) + 1
    return {
        "checks_total": len(report.checks),
        "checks_by_rule": by_check,
        "evidence_groups_by_status": group_states,
        "metric_readiness_counts": by_readiness,
        "run_readiness_counts": run_states,
        "batch_readiness": report.batch_readiness,
    }


# --------------------------------------------------------------------------
# 落盘
# --------------------------------------------------------------------------

def write_report(
    report: AdmissionReport, out_dir: Path | str, *, prefix: str = "layer3a"
) -> dict[str, str]:
    """落盘 Level 3A 三件套：检查明细、报告、运行×维度矩阵。"""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    written: dict[str, str] = {}

    checks_path = out / f"{prefix}_checks.jsonl"
    with checks_path.open("w", encoding="utf-8", newline="\n") as fh:
        for c in report.checks:
            fh.write(json.dumps(c.to_json(), ensure_ascii=False) + "\n")
    written["checks"] = str(checks_path)

    report_path = out / f"{prefix}_report.json"
    payload = {
        "schema_version": report.schema_version,
        "batch_id": report.batch_id,
        "generated_at": report.generated_at,
        "batch_readiness": report.batch_readiness,
        "allows_formal_scoring": report.allows_formal_scoring,
        "allows_internal_trial": report.allows_internal_trial,
        "summary": report.summary,
        "notes": report.notes,
        "run_readiness": report.run_readiness,
        "metric_readiness": report.metric_readiness,
        "checks": [c.to_json() for c in report.checks],
        "evidence_verdicts": [v.to_row() for v in report.verdicts],
    }
    report_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    written["report"] = str(report_path)

    matrix_path = out / f"{prefix}_matrix.csv"
    metrics = list(L.DIMENSIONS)
    with matrix_path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["运行ID", "任务ID", "平台", "运行准入"] + [L.DIMENSION_CN[m] for m in metrics])
        for rid, state in sorted(report.run_readiness.items()):
            row = report.metric_readiness.get(rid, {})
            w.writerow(
                [rid, rid.split("-")[1] if "-" in rid else "", rid.split("-")[0],
                 state] + [row.get(m, "") for m in metrics]
            )
    written["matrix"] = str(matrix_path)
    return written


def selftest(ctx: AdmissionContext | None = None) -> list[str]:
    """返回问题列表，空表示通过。接真实批次时顺带验一遍结论自洽性。"""
    problems: list[str] = []
    for rule in L.ADMISSION_RULES:
        if rule.check_id not in _RUN_RULES and rule.check_id not in _BATCH_RULES \
                and rule.check_id not in _TASK_RULES and not rule.check_id.startswith("A5"):
            problems.append(f"{rule.check_id} 没有实现执行函数")
    for g in L.EVIDENCE_GROUPS:
        if g.evidence_group_id not in _FIELD_SOURCE:
            problems.append(f"证据组 {g.evidence_group_id} 缺字段可观测性表")
        else:
            declared = set(_FIELD_SOURCE[g.evidence_group_id])
            if declared != set(g.required_fields):
                problems.append(
                    f"{g.evidence_group_id} 字段表与合同不一致："
                    f"多 {sorted(declared - set(g.required_fields))} "
                    f"少 {sorted(set(g.required_fields) - declared)}"
                )
    if ctx is None:
        return problems
    report = evaluate_batch(ctx)
    for rid, state in report.run_readiness.items():
        if state == "READY_FULL" and not report.allows_formal_scoring:
            problems.append(f"{rid} 为 READY_FULL 但批次不允许正式评分")
    if report.batch_readiness == "READY_FULL" and any(
        s != "READY_FULL" for s in report.run_readiness.values()
    ):
        problems.append("批次 READY_FULL 但存在非 READY_FULL 的运行")
    return problems
