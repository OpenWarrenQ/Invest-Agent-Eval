"""Layer 3B -- 评分后可信性检查（方案 §14）。

Layer 3A 问的是「这批**能不能**评分」，Layer 3B 问的是另一个问题：
「分**是不是**按冻结合同正确算出来的」。它不重新评价答案质量，只审
评分输入、合成算术、Judge 行为、异常闭环和发布数据。

八族定义、发布门禁六条件和降级措辞都在 :mod:`layers` 里各有一份（分别
是 ``VALIDITY_FAMILIES``／``RELEASE_GATE``／``RELEASE_DEGRADE_NOTE``）。
本模块是它们**唯一**的消费者——在它之前那三份常量是全仓孤儿，定义了却
没人读，``admission`` 甚至在注释里指向一个不存在的 ``validity`` 模块。

三条硬约束
==========

1. **本轮定不了，就报 ``HOLD``，不报 ``VALID``。** 缺数据的族（例如本轮
   根本没生成 Layer 1B 比较产物）默认 ``HOLD``；把「没检查」写成「检查
   通过」比检查失败更危险，因为后者会被人看见。
2. **``INVALID`` 只留给输入污染、版本混用、关键链路不可恢复**（方案
   §14.2 原文）。Agent 答错不进 ``INVALID``——那是 Layer 1 的事。
3. **``FAIL`` 是检查器判定，``HOLD`` 是采信状态**（Layer 3 方案 v3.1）。
   本模块只输出 ``VALID/HOLD/INVALID``，不产出 0—5 分，也不改任何普通分。

与 :mod:`admission` 的分工
==========================

准入看的是**素材**（三包齐不齐、证据够不够），可信性看的是**算出来的
东西**（Java 侧所有权合成对不对、共识阈值对不对、HardGate 有没有被擅自
执行、分母一致不一致）。两者的 ``affected_metric_ids`` 用同一套展开规则
(:func:`layers.expand_affected`)，好让异常池能把两边合并。
"""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from eval_suite.core import config as C
from eval_suite.core import layers as L
from eval_suite.core.layout_names import batch_dir

SCHEMA_VERSION = "harness-layer3b/1.0.0"

#: 人工裁决文件（方案 §15）。**可选**：不存在时，凡有待裁决项即视为未关闭。
ADJUDICATION_FILE = "adjudications.json"

#: 观察值截断长度，与 ``admission._OBSERVED_LIMIT`` 同口径，便于异常池合并。
_OBSERVED_LIMIT = 400

#: 必须**无分**的 ``score_status``（``scoring.build_dimension_scores`` 产出）。
#: 这几种状态下 ``final_score`` 非空，就是方案 §14.1「缺失与适用性」族要挡的
#: 「UNKNOWN 被错误转成 0 或 5」。
#:
#: ``pending_adjudication`` **不在此列**，这是本模块最容易搞反的一处：
#: 它在 ``scoring`` 里只在 ``score is not None`` 时才被赋值，含义是「裁决未关闭」
#: 而不是「没有分」。方案第 280 行要求先「形成临时分：保留逐维普通分、缺失权重和
#: 发布限制；在 Layer 3B 通过前不标记正式发布」——受限的是**发布标记**，不是分值
#: 本身。把它当作「无分」会让每一条待复核维度都变成假警报。
_MUST_HAVE_NO_SCORE = (
    "not_observed",
    "not_applicable",
    "unscorable_missing_evidence",
    "excluded_by_policy",
)


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------

def _clip(text: Any, limit: int = _OBSERVED_LIMIT) -> str:
    s = "" if text is None else str(text)
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _norm_model(name: Any) -> str:
    """模型名归一到统一展示名（与 ``pipeline._same_model`` 同口径）。

    ``DeepSeek-V4.1-Flash`` / ``deepseek-v4.1-flash`` / ``deepseek-v4.1-flash-huoshan``
    是同一个模型的三套写法（网关回报常带地区、日期后缀），不能因为写法不同就判成
    「双 Judge 独立」或「三平台走了不同后端模型」——后者会让 B-FA-002 假 INVALID。
    """
    return C.canonical_model(name)


#: 维度行里承载判分理由的字段，按优先级排列（与 ``layer1.judge._REASON_KEYS`` 同口径）。
#: IRAB-001 那批 25 条记录的 ``reason`` 是空串、原始 ``rationale`` 却有内容——只认
#: ``reason`` 会把「解析遗漏」误报成「模型没写理由」（Layer 3B v3 · B2/B7）。
_REASON_FIELDS = ("reason", "rationale", "rationale_text", "explanation", "justification")


def _dim_reason(dim_row: Any) -> tuple[str, str]:
    """取维度行的判分理由，返回 ``(文本, 命中的字段名)``。

    先看规范化字段，再回落到保留的原始响应 ``raw``；命中 ``raw.*`` 即代表这条是
    「解析遗漏、可回填」，与「模型确实没写理由」区分开。
    """
    if not isinstance(dim_row, Mapping):
        return "", ""
    for key in _REASON_FIELDS:
        value = dim_row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip(), key
    raw = dim_row.get("raw")
    if isinstance(raw, Mapping):
        for key in _REASON_FIELDS:
            value = raw.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip(), f"raw.{key}"
    return "", ""


def _iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _get(mapping: Any, *keys: str, default: Any = None) -> Any:
    """按多个候选键取第一个非 ``None`` 值（容忍报告侧键名漂移）。"""
    if not isinstance(mapping, Mapping):
        return default
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


# --------------------------------------------------------------------------
# 运行分母：计划数 = 有效数 + 受限数 + 失败数（方案 §8.4／§14.3／§16）
# --------------------------------------------------------------------------

#: runlog 里表示"这一格没跑成"的词。``完成(有告警)`` 不算失败——告警是交付质量
#: 问题，不是执行失败；把它算进失败数会让"失败数"虚高，反而掩盖真正的缺格。
_FAIL_MARKERS = (
    "失败", "错误", "超时", "中断", "未完成", "无响应",
    "failed", "failure", "error", "timeout", "abort", "cancel",
)


def _is_failed_run(runlog: Mapping[str, Any]) -> bool:
    blob = " ".join(
        str(runlog.get(key) or "") for key in ("status", "trace_status", "session_status")
    ).lower()
    return any(marker in blob for marker in _FAIL_MARKERS)


def _fail_reason(runlog: Mapping[str, Any]) -> str:
    return "；".join(
        f"{key}={runlog.get(key)}"
        for key in ("status", "trace_status", "session_status")
        if runlog.get(key)
    ) or "状态缺失"


def _record_restriction(record: Mapping[str, Any]) -> list[str]:
    """运行**已采集也评了分**，但按方案仍有发布限制的原因。

    受限不是失败：它的分能看，只是不能当作"完整无保留"的正式分参与跨平台排名。
    三类限制分别对应方案的三处要求——覆盖不足（§9.6）、必评维度 UNKNOWN
    （§16）、HardGate 未关闭（§14.3）。

    确定性门禁（跑满 ``MAX_CELL_ATTEMPTS`` 次仍无可用作答）在这里要单独说清楚，
    不能混进"待裁决"：它已经自动生效了（见 ``scoring.official_score_for``），
    写成"待裁决"会让读者去 06/07 页找一条根本不存在的待办。同时，被
    ``aggregation_excluded`` 的运行也要在这里留下一条——剔除必须看得见（§8.4），
    否则 B-FA-006 会拿一份漏了它的已发布清单去比对。
    """
    reasons: list[str] = []
    scores = record.get("scores") or {}
    if not scores:
        reasons.append("无视角分")
    for perspective, payload in sorted(scores.items()):
        if not isinstance(payload, Mapping):
            continue
        for finding in payload.get("hardgate") or []:
            if isinstance(finding, Mapping) and finding.get("deterministic"):
                reasons.append(
                    f"{perspective} 确定性门禁 {finding.get('level')}："
                    f"{finding.get('label')}（自动生效）"
                )
        if payload.get("aggregation_excluded"):
            reasons.append(
                f"{perspective} 已从平台汇总剔除："
                f"{payload.get('aggregation_excluded_reason') or '未注明原因'}"
            )
        for row in payload.get("dimensions") or []:
            status = str(row.get("score_status") or "")
            if status in ("pending_adjudication", "unscorable_missing_evidence",
                          "not_observed"):
                reasons.append(f"{perspective}/{row.get('dimension')}={status}")
                break
        try:
            available = float(payload.get("available_weight") or 0.0)
            total = float(payload.get("total_weight") or 0.0)
        except (TypeError, ValueError):
            available = total = 0.0
        if total > 0 and available + 1e-6 < total:
            reasons.append(f"{perspective} 覆盖 {available:g}/{total:g}")
        if str(payload.get("result_status") or "") == "pending_adjudication":
            reasons.append(f"{perspective} HardGate 待裁决")
    if any(str(f.get("human_decision") or "pending") == "pending"
           for f in (record.get("hardgates") or [])):
        reasons.append("HardGate 候选未裁决")
    return list(dict.fromkeys(reasons))


def denominator_profile(
    runlogs: Sequence[Mapping[str, Any]],
    records: Sequence[Mapping[str, Any]],
    *,
    run_readiness: Mapping[str, str] | None = None,
    planned: int = 0,
    missing_cells: Sequence[str] = (),
) -> dict[str, Any]:
    """把每条运行归入**有效／受限／失败**，并核对分母恒等式。

    ``planned`` 来自 Layer 3A 的 A1-001（``expected_runs``）。它取计划派发的格子
    数，而不是"实际跑出来的条数"——后者永远等于自己，拿它做分母等于没检查。
    """
    readiness = {str(k): str(v) for k, v in (run_readiness or {}).items()}
    by_log = {str(r.get("run_id")): r for r in runlogs if r.get("run_id")}
    by_rec = {str(r.get("run_id")): r for r in records if r.get("run_id")}
    ids = list(dict.fromkeys([*by_log, *by_rec, *readiness]))

    buckets: dict[str, list[str]] = {"有效": [], "受限": [], "失败": []}
    detail: dict[str, dict[str, str]] = {}
    for run_id in ids:
        log = by_log.get(run_id) or {}
        record = by_rec.get(run_id)
        if _is_failed_run(log):
            bucket, why = "失败", _fail_reason(log)
        elif record is None:
            bucket, why = "受限", "已采集但未进入评分（Layer 3A 未就绪或评分未产出）"
        else:
            reasons = _record_restriction(record)
            if readiness.get(run_id) in ("BLOCKED", "HOLD"):
                reasons.insert(0, f"Layer3A={readiness[run_id]}")
            if reasons:
                bucket, why = "受限", "；".join(dict.fromkeys(reasons))
            else:
                bucket, why = "有效", "无未关闭限制"
        buckets[bucket].append(run_id)
        detail[run_id] = {"run_id": run_id, "分类": bucket, "原因": why}

    actual = len(ids)
    identity = (planned == actual) if planned else None
    return {
        "计划任务数": planned,
        "实际运行数": actual,
        "有效数": len(buckets["有效"]),
        "受限数": len(buckets["受限"]),
        "失败数": len(buckets["失败"]),
        "分母一致": identity,
        "缺口数": (planned - actual) if planned else None,
        "计划内缺格": list(missing_cells),
        "恒等式": "计划任务数 = 有效数 + 受限数 + 失败数",
        "口径": ("有效=无任何发布限制；受限=已评分但存在覆盖不足、必评维度 UNKNOWN "
                 "或 HardGate 未关闭；失败=执行失败或未采集"),
        "单列清单": [detail[r] for r in ids if detail[r]["分类"] != "有效"],
        "有效运行": list(buckets["有效"]),
    }


# --------------------------------------------------------------------------
# 记录与报告
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class ValidityCheck:
    """一条检查记录（对应 Layer 3B v3 的 ``CheckResult``）。

    最小字段对齐规格：``check_id · task_id · platform · run_id · attempt_id ·
    dimension_ids · affected_metric_ids · status · evidence_refs · reason_code ·
    remediation · contract_version``。每个字段都留痕，异常才能按最小范围定位，
    修复前后的版本也才比对得出来。状态词典只有 ``VALID/HOLD/INVALID`` 三种。
    """

    family_id: str
    check_id: str
    status: str
    observed: str
    detail: str
    affected_metric_ids: tuple[str, ...] = ()
    score_action: str = ""
    remediation: str = ""
    refs: tuple[str, ...] = ()
    # -- Layer 3B v3 CheckResult 追溯字段（默认空，逐条按需填） ----------------
    spec_id: str = ""                 # 单题编号 B1–B7 / 批次编号 BB1–BB3
    task_id: str = ""
    platform: str = ""
    run_id: str = ""
    attempt_id: str = ""
    dimension_ids: tuple[str, ...] = ()
    reason_code: str = ""
    contract_version: str = ""

    def to_json(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["affected_metric_ids"] = list(self.affected_metric_ids)
        payload["refs"] = list(self.refs)
        payload["dimension_ids"] = list(self.dimension_ids)
        return payload


@dataclass
class FamilyVerdict:
    family_id: str
    name_cn: str
    status: str
    critical_for_release: bool
    checks: list[ValidityCheck] = field(default_factory=list)
    affected_metric_ids: tuple[str, ...] = ()
    score_action: str = ""
    detail: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "family_id": self.family_id,
            "name_cn": self.name_cn,
            "status": self.status,
            "critical_for_release": self.critical_for_release,
            "affected_metric_ids": list(self.affected_metric_ids),
            "spec_ids": list(L.VALIDITY_INDEX[self.family_id].spec_ids),
            "score_action": self.score_action,
            "detail": self.detail,
            "failure_effect": L.VALIDITY_INDEX[self.family_id].failure_effect,
            "checks": [c.to_json() for c in self.checks],
        }


@dataclass
class ValidityReport:
    batch_id: str = ""
    generated_at: str = ""
    families: dict[str, FamilyVerdict] = field(default_factory=dict)
    checks: list[ValidityCheck] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    release: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "batch_id": self.batch_id,
            "generated_at": self.generated_at,
            "summary": self.summary,
            "release": self.release,
            "families": {k: v.to_json() for k, v in self.families.items()},
            "checks": [c.to_json() for c in self.checks],
            "notes": list(self.notes),
        }


# --------------------------------------------------------------------------
# 上下文
# --------------------------------------------------------------------------

@dataclass
class ValidityContext:
    """一份批次产物的只读视图。缺哪份就把哪份置空，由各族自行 ``HOLD``。"""

    root: Path
    batch_id: str = ""
    eval_dir: Path | None = None
    layer3a: dict[str, Any] = field(default_factory=dict)
    results: dict[str, Any] = field(default_factory=dict)
    runlogs: list[dict[str, Any]] = field(default_factory=list)
    contract: dict[str, Any] = field(default_factory=dict)
    adjudications: dict[str, Any] = field(default_factory=dict)
    comparison: dict[str, Any] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)

    # -- 便捷视图 ---------------------------------------------------------

    @property
    def records(self) -> list[dict[str, Any]]:
        return list(self.results.get("records") or [])

    @property
    def judge_bindings(self) -> list[dict[str, Any]]:
        return list(self.results.get("judge_bindings") or [])

    @property
    def prompt_version(self) -> str:
        return str(self.results.get("prompt_version") or "")

    @property
    def diagnostics(self) -> dict[str, Any]:
        return dict(self.results.get("diagnostics") or {})

    def record(self, run_id: str) -> dict[str, Any] | None:
        for row in self.records:
            if row.get("run_id") == run_id:
                return row
        return None

    def layer3a_readiness(self, run_id: str, metric_id: str) -> str:
        table = _get(self.layer3a, "metric_readiness", default={}) or {}
        return str((table.get(run_id) or {}).get(metric_id) or "")


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                out.append(json.loads(line))
    except Exception:
        return []
    return out


def load_context(root: str | Path, *, batch_id: str = "") -> ValidityContext:
    """读取一个批次的全部产物。**不抛异常**：缺什么记在 ``missing`` 里。"""
    root = Path(root)
    ctx = ValidityContext(root=root)
    ctx.eval_dir = batch_dir(root, "05_evaluation")
    ctx.eval_dir.mkdir(parents=True, exist_ok=True)

    def take(name: str, loader, attr: str, default):
        path = (ctx.eval_dir / name if not name.endswith(".jsonl")
                else batch_dir(root, "04_runlogs") / name)
        value = loader(path)
        if value in (None, {}, []):
            ctx.missing.append(str(path))
        setattr(ctx, attr, value if value is not None else default)

    take("layer3a_report.json", _read_json, "layer3a", {})
    take("eval_results.json", _read_json, "results", {})
    take("runlogs.jsonl", _read_jsonl, "runlogs", [])
    take("layer1b_comparison.json", _read_json, "comparison", {})

    contract_path = batch_dir(root, "03_compiled_assets") / "contract.json"
    ctx.contract = _read_json(contract_path) or {}
    if not ctx.contract:
        ctx.missing.append(str(contract_path))

    adj_path = ctx.eval_dir / ADJUDICATION_FILE
    ctx.adjudications = _read_json(adj_path) or {}   # 缺省即「没有任何裁决」

    ctx.batch_id = (
        batch_id
        or str(_get(ctx.layer3a, "batch_id", default="") or "")
        or str(_get(ctx.results, "batch_id", default="") or "")
        or root.name
    )
    return ctx


# --------------------------------------------------------------------------
# 检查记录构造 + 族内聚合
# --------------------------------------------------------------------------

#: 族 → 默认的 Layer 3B v3 检查编号。单条检查若要挂到别的编号（例如 B6-B 三视角
#: 复算落在比较族下、BB1–BB3 落在公平族下），在 ``_rec(..., spec_id=...)`` 里覆盖。
_FAMILY_SPEC: dict[str, str] = {
    fid: fam.spec_ids[0] for fid, fam in L.VALIDITY_INDEX.items() if fam.spec_ids
}


def _rec(
    family: str,
    check_id: str,
    status: str,
    observed: Any,
    detail: str,
    *,
    affected: Sequence[str] = (),
    score_action: str = "",
    remediation: str = "",
    refs: Iterable[str] = (),
    spec_id: str = "",
    task_id: str = "",
    platform: str = "",
    run_id: str = "",
    attempt_id: str = "",
    dimension_ids: Iterable[str] = (),
    reason_code: str = "",
    contract_version: str = "",
) -> ValidityCheck:
    assert status in L.VALIDITY_STATUS, f"非法可信性状态：{status}"
    if score_action:
        assert score_action in L.SCORE_ACTIONS, f"非法 score_action：{score_action}"
    metrics = L.expand_affected(affected) if affected else ()
    return ValidityCheck(
        family_id=family,
        check_id=check_id,
        status=status,
        observed=_clip(observed),
        detail=detail,
        affected_metric_ids=metrics,
        score_action=score_action,
        remediation=remediation,
        refs=tuple(str(r) for r in refs),
        spec_id=spec_id or _FAMILY_SPEC.get(family, ""),
        task_id=task_id,
        platform=platform,
        run_id=run_id,
        attempt_id=attempt_id,
        dimension_ids=tuple(str(d) for d in dimension_ids),
        reason_code=reason_code,
        contract_version=contract_version,
    )


_SEVERITY = {"VALID": 0, "HOLD": 1, "INVALID": 2}


def worst_validity(statuses: Iterable[str]) -> str:
    """取最坏者。空集合返回 ``VALID``（无事可报即无异常）。

    注意与 :func:`layers.worst_readiness` 是**两套词典**：那边 ``N/A``
    算最轻，这边没有 ``N/A``——一个族要么查了、要么查出问题、要么查不了。
    """
    worst = "VALID"
    for status in statuses:
        if _SEVERITY.get(status, 0) > _SEVERITY[worst]:
            worst = status
    return worst


def _roll_family(family_id: str, checks: list[ValidityCheck]) -> FamilyVerdict:
    family = L.VALIDITY_INDEX[family_id]
    status = worst_validity(c.status for c in checks)
    affected: list[str] = []
    for check in checks:
        for metric in check.affected_metric_ids:
            if metric not in affected:
                affected.append(metric)
    action = next((c.score_action for c in reversed(checks) if c.score_action), "")
    bad = [c for c in checks if c.status != "VALID"]
    detail = (
        "；".join(f"{c.check_id}={c.status}" for c in bad)
        if bad else "全部检查通过"
    )
    return FamilyVerdict(
        family_id=family_id,
        name_cn=family.name_cn,
        status=status,
        critical_for_release=family.critical_for_release,
        checks=checks,
        affected_metric_ids=tuple(affected or L.expand_affected(family.affected)),
        score_action=action,
        detail=detail,
    )


# --------------------------------------------------------------------------
# 族 1：输入绑定（Judge/Validator 是否引用正确的 Task/Answer/Gold/Rubric 及哈希）
# --------------------------------------------------------------------------

def check_input_binding(ctx: ValidityContext) -> list[ValidityCheck]:
    out: list[ValidityCheck] = []
    records = ctx.records
    if not records:
        return [_rec("L3B-INPUT", "B-IN-000", "HOLD", "无评分记录",
                     "eval_results.json 无 records，输入绑定无从核对",
                     affected=("ALL",), score_action="HOLD_AFFECTED",
                     remediation="先完成 eval 阶段再跑本模块")]

    # B-IN-001 Prompt 版本全体一致且与 diagnostics 声明相符。
    declared = ctx.prompt_version
    hashes = {str(j.get("prompt_hash") or "") for r in records
              for j in (r.get("judge_outputs") or {}).values()}
    if not declared:
        out.append(_rec("L3B-INPUT", "B-IN-001", "INVALID", "prompt_version 为空",
                        "评分结果未声明 Judge 提示词版本，无法追溯评分依据",
                        affected=("ALL",), score_action="BLOCK_BATCH",
                        remediation="重新执行 eval，确保 results.prompt_version 落盘"))
    elif hashes == {declared}:
        out.append(_rec("L3B-INPUT", "B-IN-001", "VALID",
                        f"prompt_hash={declared}（{len(records)} 条运行一致）",
                        "全部 Judge 输出引用同一提示词版本，且与结果声明的版本一致"))
    elif "" in hashes:
        out.append(_rec("L3B-INPUT", "B-IN-001", "HOLD",
                        f"缺失 {sum(1 for r in records for j in (r.get('judge_outputs') or {}).values() if not j.get('prompt_hash'))} 条",
                        "有 Judge 输出未记录 prompt_hash，该条分数不可追溯到提示词版本",
                        affected=("ALL",), score_action="HOLD_AFFECTED",
                        remediation="补齐 prompt_hash 后重跑该运行的评分"))
    else:
        out.append(_rec("L3B-INPUT", "B-IN-001", "INVALID",
                        f"版本集合 {sorted(hashes)}，声明 {declared}",
                        "同一批次内出现多个提示词版本，属方案 §14.2 的版本混用",
                        affected=("ALL",), score_action="BLOCK_BATCH",
                        remediation="按同一提示词版本重跑全部运行的评分，不得混批"))

    # B-IN-002 同一运行内两位 Judge 的输入包一致。
    mismatched: list[str] = []
    empty: list[str] = []
    for record in records:
        outputs = list((record.get("judge_outputs") or {}).values())
        hashes_here = {str(j.get("packet_hash") or "") for j in outputs}
        if "" in hashes_here:
            empty.append(str(record.get("run_id")))
        elif len(hashes_here) > 1:
            mismatched.append(str(record.get("run_id")))
    if mismatched:
        out.append(_rec("L3B-INPUT", "B-IN-002", "INVALID",
                        f"{len(mismatched)} 条运行双 Judge 输入包哈希不同，例 {mismatched[:3]}",
                        "同一运行的两位 Judge 收到不同输入包，双盲比较前提不成立",
                        affected=("ALL",), score_action="BLOCK_BATCH",
                        remediation="检查 build_packet 的确定性，重跑受影响运行的评分",
                        refs=mismatched[:10]))
    elif empty:
        out.append(_rec("L3B-INPUT", "B-IN-002", "HOLD",
                        f"{len(empty)} 条运行缺 packet_hash，例 {empty[:3]}",
                        "输入包哈希缺失，无法证明两位 Judge 看的是同一份材料",
                        affected=("ALL",), score_action="HOLD_AFFECTED",
                        remediation="补记 packet_hash 后重跑", refs=empty[:10]))
    else:
        out.append(_rec("L3B-INPUT", "B-IN-002", "VALID",
                        f"{len(records)} 条运行双 Judge 输入包哈希一致",
                        "同一运行的两位 Judge 引用同一输入包"))

    # B-IN-003 跨运行不得共用输入包（串包/复用缓存会让两个候选拿到同一份材料）。
    by_hash: dict[str, list[str]] = {}
    for record in records:
        outputs = list((record.get("judge_outputs") or {}).values())
        digest = str(outputs[0].get("packet_hash") or "") if outputs else ""
        if digest:
            by_hash.setdefault(digest, []).append(str(record.get("run_id")))
    collided = {h: runs for h, runs in by_hash.items() if len(runs) > 1}
    if not by_hash:
        out.append(_rec("L3B-INPUT", "B-IN-003", "HOLD", "无可比对的输入包哈希",
                        "缺 packet_hash，跨运行串包检查无法执行",
                        affected=("ALL",), score_action="HOLD_AFFECTED"))
    elif collided:
        sample = list(collided.values())[0]
        out.append(_rec("L3B-INPUT", "B-IN-003", "HOLD",
                        f"{len(collided)} 组输入包被多条运行共用，例 {sample}",
                        "多条运行拿到完全相同的输入包。若答案原文确实逐字相同则属正常，"
                        "但必须先人工确认不是输入装配复用；未确认前该组运行的评分按 HOLD 处置",
                        affected=("ALL",), score_action="HOLD_AFFECTED",
                        remediation="逐组核对答案原文是否真的相同；若为装配复用则重跑受影响运行",
                        refs=[r for runs in collided.values() for r in runs][:10]))
    else:
        out.append(_rec("L3B-INPUT", "B-IN-003", "VALID",
                        f"{len(by_hash)} 个输入包哈希互不相同",
                        "无跨运行输入包复用"))

    # B-IN-004 Validator 结果必须落在正式九维口径上（短名未翻回即口径混用）。
    legal = set(C.DIMENSIONS)
    stray: dict[str, str] = {}
    for record in records:
        for key in (record.get("validator_dimensions") or {}):
            if key not in legal:
                stray.setdefault(key, str(record.get("run_id")))
    if stray:
        out.append(_rec("L3B-INPUT", "B-IN-004", "INVALID",
                        f"非正式口径的维度键：{sorted(stray)[:6]}",
                        "Validator 结果出现九维以外的键名，线格式短名未翻回 metric_id，"
                        "下游按 metric_id 取值会整段取空",
                        affected=("ALL",), score_action="BLOCK_BATCH",
                        remediation="在 pipeline 归一化处调用 config.to_metric_id 后重跑",
                        refs=sorted(stray.values())[:10]))
    else:
        out.append(_rec("L3B-INPUT", "B-IN-004", "VALID",
                        f"{len(records)} 条运行的 Validator 维度键均在九维口径内",
                        "Validator 结果口径与九维定义一致"))
    return out


# --------------------------------------------------------------------------
# 族 2：Judge 有效性（模型与提示词版本、Schema、维度覆盖、理由证据、双判独立）
# --------------------------------------------------------------------------

def check_judge_validity(ctx: ValidityContext) -> list[ValidityCheck]:
    out: list[ValidityCheck] = []
    records = ctx.records
    if not records:
        return [_rec("L3B-JUDGE", "B-JD-000", "HOLD", "无评分记录",
                     "无 Judge 输出可审", affected=("ALL",),
                     score_action="HOLD_AFFECTED")]

    # B-JD-001 评委绑定可解析（探针实测过，而非只是配置里写了名字）。
    bindings = ctx.judge_bindings
    if not bindings:
        out.append(_rec("L3B-JUDGE", "B-JD-001", "INVALID", "judge_bindings 为空",
                        "结果未记录评委绑定，无法证明评委模型可用且与被测平台不同源",
                        affected=("ALL",), score_action="BLOCK_BATCH",
                        remediation="重跑 eval，确保 judge_bindings 落盘"))
    else:
        unresolved = [b for b in bindings if not str(b.get("resolved") or "")]
        probes_ok = {
            str(b.get("judge_id")): any(p.get("ok") for p in (b.get("probes") or []))
            for b in bindings
        }
        if unresolved or not all(probes_ok.values()):
            out.append(_rec("L3B-JUDGE", "B-JD-001", "INVALID",
                            f"未解析：{[str(b.get('judge_id')) for b in unresolved]}；"
                            f"探针未通：{[k for k, v in probes_ok.items() if not v]}",
                            "存在未能解析到实测模型的评委，其打分离线不可复现",
                            affected=("ALL",), score_action="BLOCK_BATCH",
                            remediation="确认网关可达后重跑 eval"))
        else:
            out.append(_rec("L3B-JUDGE", "B-JD-001", "VALID",
                            f"{len(bindings)} 位评委均探针命中："
                            + "、".join(f"{b.get('judge_id')}→{b.get('resolved')}" for b in bindings),
                            "评委模型按实测探针解析，非仅配置声明"))

    # B-JD-002 双 Judge 独立性：归一化模型名必须不同（且都不与被测平台同源）。
    resolved = [_norm_model(b.get("resolved")) for b in bindings if b.get("resolved")]
    if len(resolved) >= 2 and len(set(resolved)) < len(resolved):
        out.append(_rec("L3B-JUDGE", "B-JD-002", "INVALID",
                        f"归一化后模型重复：{resolved}",
                        "两位评委解析到同一模型，双盲独立评审不成立（等于自评）",
                        affected=("ALL",), score_action="BLOCK_BATCH",
                        remediation="为 J1/J2 配置不同模型族后重跑 eval"))
    else:
        observed_models = {
            _norm_model(_get(r.get("telemetry") or {}, "model", default=""))
            for r in ctx.runlogs
        } - {""}
        clash = sorted(m for m in resolved if m in observed_models)
        if clash:
            out.append(_rec("L3B-JUDGE", "B-JD-002", "INVALID",
                            f"评委模型与被测平台同源：{clash}",
                            "评委会给自己的输出打分，违反「评委不得与受测 harness 同模型」",
                            affected=("ALL",), score_action="BLOCK_BATCH",
                            remediation="更换评委模型后重跑 eval"))
        elif not resolved:
            out.append(_rec("L3B-JUDGE", "B-JD-002", "HOLD", "无法比对",
                            "缺 resolved 模型名，独立性无从判定",
                            affected=("ALL",), score_action="HOLD_AFFECTED"))
        else:
            out.append(_rec("L3B-JUDGE", "B-JD-002", "VALID",
                            f"评委模型 {resolved} 互不相同，且不属被测平台模型 {sorted(observed_models)}",
                            "双评委独立，且与被测平台不同源"))

    # B-JD-003 每位 Judge 的每次调用都成功（失败的重试后仍失败必须可见）。
    failed: list[str] = []
    for record in records:
        for judge_id, output in (record.get("judge_outputs") or {}).items():
            if not output.get("ok"):
                failed.append(f"{record.get('run_id')}/{judge_id}")
    if failed:
        out.append(_rec("L3B-JUDGE", "B-JD-003", "HOLD",
                        f"{len(failed)} 次调用返回无效输出，例 {failed[:3]}",
                        "存在无效 Judge 输出。方案 §14.1 规定有限重试，仍失败则 "
                        "REVIEW_REQUIRED——不得默默用单评委分充当共识",
                        affected=("ALL",), score_action="HOLD_AFFECTED",
                        remediation="重试该批调用；仍失败则进入人工异常池",
                        refs=failed[:10]))
    else:
        out.append(_rec("L3B-JUDGE", "B-JD-003", "VALID",
                        f"{len(records)} 条运行 × 每位评委输出均有效",
                        "无无效 Judge 输出"))

    # B-JD-004 维度覆盖：该题权重大于 0 的维度，Judge 必须逐个给出条目。
    missing_cov: list[str] = []
    for record in records:
        expected = {
            d.get("dimension") for d in _dims_of(record, "P1")
            if float(d.get("weight") or 0) > 0
            and d.get("score_status") != "excluded_by_policy"
        }
        for judge_id, output in (record.get("judge_outputs") or {}).items():
            present = set((output.get("dimensions") or {}))
            gap = sorted(expected - present)
            if gap:
                missing_cov.append(f"{record.get('run_id')}/{judge_id} 缺 {gap}")
    if missing_cov:
        out.append(_rec("L3B-JUDGE", "B-JD-004", "HOLD",
                        f"{len(missing_cov)} 处维度未覆盖，例 {missing_cov[:2]}",
                        "Judge 输出未覆盖该题全部启用维度，这些维度无法形成共识分",
                        affected=("ALL",), score_action="HOLD_METRIC",
                        remediation="按启用维度补评后重跑；补评前该维度按 UNKNOWN 处理",
                        refs=missing_cov[:10]))
    else:
        out.append(_rec("L3B-JUDGE", "B-JD-004", "VALID",
                        f"{len(records)} 条运行的启用维度均被两位评委覆盖",
                        "无维度漏评"))

    # B-JD-005 Schema 与取值范围：score∈[0,5]、reason 非空、证据可引用。
    bad_score: list[str] = []
    no_reason: list[str] = []
    parse_slip: list[str] = []
    no_evidence: list[str] = []
    for record in records:
        for judge_id, output in (record.get("judge_outputs") or {}).items():
            for dim, dim_row in (output.get("dimensions") or {}).items():
                raw = dim_row.get("score")
                if raw is not None:
                    try:
                        score = float(raw)
                    except (TypeError, ValueError):
                        bad_score.append(f"{record.get('run_id')}/{judge_id}/{dim}={raw!r}")
                        continue
                    if not (0.0 <= score <= 5.0):
                        bad_score.append(f"{record.get('run_id')}/{judge_id}/{dim}={score}")
                reason_text, reason_source = _dim_reason(dim_row)
                if not reason_text:
                    no_reason.append(f"{record.get('run_id')}/{judge_id}/{dim}")
                elif reason_source.startswith("raw."):
                    # 原始返回里有理由、只是没规范化——属「解析遗漏」，不是「没写理由」。
                    parse_slip.append(f"{record.get('run_id')}/{judge_id}/{dim}")
                if not (dim_row.get("evidence") or dim_row.get("answer_refs")
                        or dim_row.get("evidence_refs")):
                    no_evidence.append(f"{record.get('run_id')}/{judge_id}/{dim}")
    if bad_score:
        out.append(_rec("L3B-JUDGE", "B-JD-005", "INVALID",
                        f"{len(bad_score)} 处分值越界，例 {bad_score[:3]}",
                        "存在 0—5 以外的维度分，评分合同被破坏",
                        affected=("ALL",), score_action="BLOCK_BATCH",
                        remediation="检查 Judge 输出解析与 clamp，重跑受影响维度"))
    else:
        out.append(_rec("L3B-JUDGE", "B-JD-005", "VALID",
                        f"{len(records)} 条运行的分值均在 0—5 内",
                        "取值范围合法"))

    if parse_slip and not no_reason:
        # 理由本来就在原始返回里，修复解析并重新导出即可，**不要求模型重写**（v3 · B2）。
        out.append(_rec("L3B-JUDGE", "B-JD-007", "HOLD",
                        f"{len(parse_slip)} 处维度分的理由仅存在于原始返回"
                        f"（如 rationale），例 {parse_slip[:3]}",
                        "这些维度分有判分理由，只是规范化时漏回了；按字段优先级重新导出"
                        "即可，不必重跑评委，更不得静默改写原 Judge 分",
                        affected=("ALL",), spec_id="B2", score_action="HOLD_METRIC",
                        remediation="按 reason→rationale 优先级回填后重新导出，保留原始响应",
                        refs=parse_slip[:10]))
    elif no_reason:
        out.append(_rec("L3B-JUDGE", "B-JD-006", "HOLD",
                        f"{len(no_reason)} 处维度分无理由，例 {no_reason[:3]}",
                        "方案 §14.1 要求 Judge 输出理由，无理由的分不可审计、"
                        "也无法在人工复核时被推翻（且原始返回里也确无理由字段）",
                        affected=("ALL",), score_action="HOLD_METRIC",
                        remediation="有限重试该维度评分；仍失败则转人工或标为无效输出",
                        refs=no_reason[:10]))
    elif no_evidence:
        out.append(_rec("L3B-JUDGE", "B-JD-006", "HOLD",
                        f"{len(no_evidence)} 处维度分无证据引用，例 {no_evidence[:3]}",
                        "有理由但无 answer_refs/evidence，主张无法定位到答案原文",
                        affected=("ALL",), score_action="HOLD_METRIC",
                        remediation="要求 Judge 补充证据引用后重跑", refs=no_evidence[:10]))
    else:
        out.append(_rec("L3B-JUDGE", "B-JD-006", "VALID",
                        f"{len(records)} 条运行的维度分均带理由与证据引用",
                        "理由与证据齐备，可审计"))
    return out


def _dims_of(record: Mapping[str, Any], perspective: str) -> list[dict[str, Any]]:
    """取某视角下的维度行列表（``scores`` 是 perspective -> RunScore）。"""
    scores = record.get("scores") or {}
    payload = scores.get(perspective) or next(iter(scores.values()), {}) or {}
    return list(payload.get("dimensions") or [])


# --------------------------------------------------------------------------
# 族 3：绝对评分合成（所有权、Validator 映射、Hybrid 上限、共识、分歧阈值）
# --------------------------------------------------------------------------

def check_absolute_composition(ctx: ValidityContext) -> list[ValidityCheck]:
    out: list[ValidityCheck] = []
    records = ctx.records
    if not records:
        return [_rec("L3B-ABSOLUTE", "B-AB-000", "HOLD", "无评分记录",
                     "无合成结果可复核", affected=("ALL",), score_action="HOLD_AFFECTED",
                     spec_id="B3")]

    ownership_bad: list[str] = []
    hybrid_bad: list[str] = []
    consensus_bad: list[str] = []
    range_bad: list[str] = []
    weight_bad: list[str] = []
    disagree_open: list[str] = []

    for record in records:
        run_id = str(record.get("run_id"))
        consensus = record.get("consensus") or {}
        for perspective in ("P1", "P2"):
            dims = _dims_of(record, perspective)
            if not dims:
                continue
            total = available = 0.0
            scored_count = 0
            for row in dims:
                dim = str(row.get("dimension"))
                tag = f"{run_id}/{perspective}/{dim}"
                weight = float(row.get("weight") or 0.0)
                if row.get("score_status") == "excluded_by_policy":
                    continue
                total += weight
                final = row.get("final_score")
                if final is not None:
                    available += weight
                    scored_count += 1
                    if not (0.0 <= float(final) <= 5.0):
                        range_bad.append(f"{tag}={final}")

                owner = str(row.get("ownership") or "")
                source = str(row.get("final_source") or "")
                judge = row.get("judge_consensus")
                cap = row.get("validator_cap")

                # 所有权 → 合成来源必须对得上。
                #
                # 例外是 L2 三维：按 2026-10-20 的口径，它们的最终分是「Judge 共识
                # 与过程引擎分」的合成分，来源因此是 layer2_blend/layer2_process/
                # judge_proxy，不再等于资产里写的 validator_only/hybrid。这里改查
                # **合成本身算得对不对**，而不是拿旧来源去否定新口径。
                if final is None:
                    if source not in ("not_scored", "excluded_by_policy"):
                        ownership_bad.append(f"{tag} 无分但来源={source}")
                elif dim in C.L2_METRICS and source in (
                        "layer2_blend", "layer2_process", "judge_proxy"):
                    process = row.get("process_score")
                    if source == "layer2_blend":
                        if judge is None or process is None:
                            ownership_bad.append(
                                f"{tag} blend 缺一侧（judge={judge} process={process}）")
                        else:
                            # 合成权重**逐维度**取，与 ``scoring`` 同源：全批默认 5:5，
                            # 但功能路径/失败恢复是 5:5、执行效率是 4:6。这里是唯一
                            # 会「检查器 vs 评分器各算一套」的地方——按全局 5:5 复核
                            # 效率维会给每一批都报一处假 INVALID，连带 B-AB-002 与
                            # L3B-ABSOLUTE 整族不过、发布门禁 INVALID。
                            wj, wp = C.LAYER2_BLEND_BY_METRIC.get(
                                dim, (C.LAYER2_BLEND_JUDGE, C.LAYER2_BLEND_PROCESS))
                            weight_sum = wj + wp
                            expect = round(
                                (float(judge) * wj + float(process) * wp) / weight_sum, 2)
                            if abs(float(final) - expect) > 0.011:
                                hybrid_bad.append(
                                    f"{tag} blend 记录 {final}，按 "
                                    f"J×{wj}+P×{wp} 应为 {expect}")
                    elif source == "layer2_process":
                        if process is None or abs(float(final) - float(process)) > 1e-6:
                            hybrid_bad.append(
                                f"{tag} layer2_process 记录 {final}，过程分应为 {process}")
                    else:  # judge_proxy
                        if judge is None or abs(float(final) - float(judge)) > 1e-6:
                            hybrid_bad.append(
                                f"{tag} judge_proxy 记录 {final}，Judge 共识应为 {judge}")
                elif owner == "validator_only" and source != "validator":
                    ownership_bad.append(f"{tag} validator_only 却取 {source}")
                elif owner == "judge_only" and source != "judge_consensus":
                    ownership_bad.append(f"{tag} judge_only 却取 {source}")
                elif owner == "hybrid":
                    if cap is None:
                        expect = judge
                    elif judge is None:
                        expect = None
                    else:
                        expect = min(float(judge), float(cap))
                    if expect is None or abs(float(final) - float(expect)) > 1e-6:
                        hybrid_bad.append(
                            f"{tag} hybrid 记录 {final}，按 MIN(J={judge}, C={cap}) 应为 {expect}")

                # 共识规则与分差阈值必须自洽。
                crow = consensus.get(dim) or {}
                if crow:
                    diff = crow.get("difference")
                    rule = str(crow.get("rule") or "")
                    if diff is not None:
                        expected_prefix = (
                            "difference_0" if diff == 0 else
                            "difference_1" if diff == 1 else
                            "difference_ge_2"
                        )
                        if not rule.startswith(expected_prefix):
                            consensus_bad.append(f"{tag} 分差 {diff} 却记 rule={rule}")
                        if diff >= 2:
                            if not crow.get("mandatory_review"):
                                disagree_open.append(f"{tag} 分差 {diff} 未标记强制复核")
                if row.get("mandatory_review") and final is not None:
                    disagree_open.append(f"{tag} 待复核却已计入普通分")

            recorded_total = float(_get(record.get("scores", {}).get(perspective) or {},
                                        "total_weight", default=-1.0))
            recorded_avail = float(_get(record.get("scores", {}).get(perspective) or {},
                                        "available_weight", default=-1.0))
            if recorded_avail > recorded_total + 1e-6:
                weight_bad.append(f"{run_id}/{perspective} 可用权重 {recorded_avail} > 总权重 {recorded_total}")
            if available > 0 and abs(recorded_avail - available) > 0.01:
                weight_bad.append(
                    f"{run_id}/{perspective} 可用权重记录 {recorded_avail}，逐维累加 {available:.2f}")
            counted = int(_get(record.get("scores", {}).get(perspective) or {},
                               "scored_dimension_count", default=-1))
            if counted >= 0 and counted != scored_count:
                weight_bad.append(
                    f"{run_id}/{perspective} 可评分维度数记录 {counted}，逐维计数 {scored_count}")

    out.append(_rec("L3B-ABSOLUTE", "B-AB-001",
                    "INVALID" if ownership_bad else "VALID",
                    f"{len(ownership_bad)} 处所有权与合成来源不符" if ownership_bad
                    else f"{len(records)} 条运行的所有权合成一致",
                    "所有权决定取 Validator 分、Judge 共识还是 MIN，取错即口径错"
                    + (f"；例 {ownership_bad[:3]}" if ownership_bad else ""),
                    affected=("ALL",), score_action="HOLD_AFFECTED" if ownership_bad else "",
                    remediation="按 ownership 重算受影响维度，不改原始 Judge 输出" if ownership_bad else "",
                    spec_id="B4",
                    refs=ownership_bad[:10]))

    out.append(_rec("L3B-ABSOLUTE", "B-AB-002",
                    "INVALID" if hybrid_bad else "VALID",
                    f"{len(hybrid_bad)} 处 Hybrid 上限不符" if hybrid_bad
                    else "Hybrid 维度均满足 S=MIN(Judge, Validator上限)",
                    "方案 §9.6 规定 hybrid 默认 S=MIN(J,C)，无合法缺口时 C=5；"
                    "计算错误会让答对的维度被无由压低"
                    + (f"；例 {hybrid_bad[:3]}" if hybrid_bad else ""),
                    affected=("ALL",), score_action="HOLD_AFFECTED" if hybrid_bad else "",
                    remediation="重算受影响维度，不直接改原始 Judge 输出" if hybrid_bad else "",
                    spec_id="B3",
                    refs=hybrid_bad[:10]))

    out.append(_rec("L3B-ABSOLUTE", "B-AB-003",
                    "HOLD" if consensus_bad else "VALID",
                    f"{len(consensus_bad)} 处共识规则与分差不符" if consensus_bad
                    else "共识规则与分差阈值自洽（0/1/≥2 三档）",
                    "方案 §9.5 的双 Judge 三档规则：0 取共同分、1 取均值、≥2 强制复核"
                    + (f"；例 {consensus_bad[:3]}" if consensus_bad else ""),
                    affected=("ALL",), score_action="HOLD_AFFECTED" if consensus_bad else "",
                    remediation="按 double-judge 协议重算共识分" if consensus_bad else "",
                    spec_id="B4",
                    refs=consensus_bad[:10]))

    out.append(_rec("L3B-ABSOLUTE", "B-AB-004",
                    "HOLD" if disagree_open else "VALID",
                    f"{len(disagree_open)} 处待复核项已进入普通分" if disagree_open
                    else "无未决分歧被计入普通分",
                    "分差≥2 或标记强制复核的维度不得在裁决前计入正式分"
                    + (f"；例 {disagree_open[:3]}" if disagree_open else ""),
                    affected=("ALL",), score_action="HOLD_METRIC" if disagree_open else "",
                    remediation="先完成人工裁决，再决定该维度是否计分" if disagree_open else "",
                    spec_id="B4",
                    refs=disagree_open[:10]))

    out.append(_rec("L3B-ABSOLUTE", "B-AB-005",
                    "INVALID" if (range_bad or weight_bad) else "VALID",
                    f"越界 {len(range_bad)} 处、权重不符 {len(weight_bad)} 处"
                    if (range_bad or weight_bad) else "维度分与可用权重账目一致",
                    "维度分须落在 0—5，可用权重不得超过总权重，且可评分维度数须与逐维累加一致；"
                    "对不上说明有维度被静默丢弃或重复计入"
                    + (f"；例 {(range_bad + weight_bad)[:3]}" if (range_bad or weight_bad) else ""),
                    affected=("ALL",), score_action="BLOCK_BATCH" if (range_bad or weight_bad) else "",
                    remediation="修正权重累加逻辑后重跑" if (range_bad or weight_bad) else "",
                    spec_id="B4",
                    refs=(range_bad + weight_bad)[:10]))
    return out


# --------------------------------------------------------------------------
# 族 4：多答案比较（首轮泄漏、候选完整、顺序/并列/未决自洽）
# --------------------------------------------------------------------------

def check_comparison(ctx: ValidityContext) -> list[ValidityCheck]:
    """Layer 1B 产物的可信性。

    本轮**没有** Layer 1B 产物时一律 ``HOLD`` 而不是 ``VALID``：方案
    §14.1 这一族要查的是「首轮有没有泄漏原分」「候选集是否完整」，没有
    比较结果就没有可查对象，说「通过」等于把未执行说成合格。
    """
    payload = ctx.comparison
    if not payload:
        return [_rec("L3B-COMPARISON", "B-CP-000", "HOLD",
                     f"未见 Layer 1B 比较产物（{ADJUDICATION_FILE} 同级目录下 "
                     "layer1b_comparison.json 缺失）",
                     "本轮未执行多答案匿名比较，比较族的四项检查无从执行。"
                     "按 §14.1 记为 HOLD，不得记为 VALID",
                     affected=("L1_RESULT_METRICS",),
                     score_action="BLOCK_OR_LIMIT_COMPARISON",
                     remediation="执行 Layer 1B 比较后重跑本族检查")]

    out: list[ValidityCheck] = []
    groups = list(payload.get("groups") or [])
    if not groups:
        out.append(_rec("L3B-COMPARISON", "B-CP-001", "HOLD", "比较产物为空",
                        "存在比较文件但无比较组", affected=("L1_RESULT_METRICS",),
                        score_action="BLOCK_OR_LIMIT_COMPARISON"))
        return out

    leaked: list[str] = []
    incomplete: list[str] = []
    order_inconsistent: list[str] = []
    for group in groups:
        gid = str(group.get("comparison_id") or group.get("task_id") or "?")
        rounds = list(group.get("rounds") or [])
        if not rounds:
            incomplete.append(f"{gid} 无比较轮次")
            continue
        first = rounds[0]
        leaked_keys = [k for k in ("absolute_score", "prior_scores", "harness_identity",
                                   "original_score", "layer2_scores")
                       if first.get(k)]
        if leaked_keys:
            leaked.append(f"{gid} 首轮含 {leaked_keys}")
        candidates = list(group.get("candidate_run_ids") or [])
        seen = {str(c) for r in rounds for c in (r.get("candidates") or [])}
        missing = sorted(set(map(str, candidates)) - seen)
        if missing:
            incomplete.append(f"{gid} 未参与比较 {missing}")
        # 顺序、并列、未决三者的自洽：同一轮里一个候选不能既被判先后又出现在并列组。
        for idx, rnd in enumerate(rounds):
            ranked = [tuple(map(str, g)) for g in (rnd.get("ranking_groups") or [])]
            flat = [c for g in ranked for c in g]
            if len(flat) != len(set(flat)):
                order_inconsistent.append(f"{gid} 第{idx + 1}轮同一候选出现在多个并列组")
            for group_a, group_b in zip(ranked, ranked[1:]):
                overlap = set(group_a) & set(group_b)
                if overlap:
                    order_inconsistent.append(
                        f"{gid} 第{idx + 1}轮并列组重叠 {sorted(overlap)}")

    out.append(_rec("L3B-COMPARISON", "B-CP-001",
                    "INVALID" if leaked else "VALID",
                    f"{len(leaked)} 组首轮泄漏" if leaked else f"{len(groups)} 组首轮无泄漏",
                    "方案 §10.3 要求首轮严格排除绝对分、原评分理由、平台排名和 Layer 2 分"
                    + (f"；{leaked[:3]}" if leaked else ""),
                    affected=("L1_RESULT_METRICS",),
                    score_action="BLOCK_OR_LIMIT_COMPARISON" if leaked else "",
                    remediation="重新装配匿名输入后复判" if leaked else "",
                    refs=leaked[:10]))

    out.append(_rec("L3B-COMPARISON", "B-CP-002",
                    "HOLD" if incomplete else "VALID",
                    f"{len(incomplete)} 组候选不完整" if incomplete else "候选集完整",
                    "新增候选或替换答案必须生成新集合版本；候选未参与比较时"
                    "不能自动排最后（§10.2）"
                    + (f"；{incomplete[:3]}" if incomplete else ""),
                    affected=("L1_RESULT_METRICS",),
                    score_action="HOLD_AFFECTED" if incomplete else "",
                    remediation="补齐候选后新建子集合重比" if incomplete else "",
                    refs=incomplete[:10]))

    out.append(_rec("L3B-COMPARISON", "B-CP-003",
                    "HOLD" if order_inconsistent else "VALID",
                    f"{len(order_inconsistent)} 处顺序不自洽" if order_inconsistent
                    else "顺序、并列与未决关系自洽",
                    "同一候选不得同时出现在多个并列组；证据不足应写未决关系而非并列（§10.4）"
                    + (f"；{order_inconsistent[:3]}" if order_inconsistent else ""),
                    affected=("L1_RESULT_METRICS",),
                    score_action="HOLD_AFFECTED" if order_inconsistent else "",
                    remediation="重排复判" if order_inconsistent else "",
                    refs=order_inconsistent[:10]))
    return out


# --------------------------------------------------------------------------
# 族 5：缺失与适用性（UNKNOWN/N/A/HOLD 是否被错误转成 0、5 或静默删权）
# --------------------------------------------------------------------------

def check_missing(ctx: ValidityContext) -> list[ValidityCheck]:
    out: list[ValidityCheck] = []
    records = ctx.records
    if not records:
        return [_rec("L3B-MISSING", "B-MS-000", "HOLD", "无评分记录",
                     "无状态可核", affected=("ALL",), score_action="HOLD_AFFECTED")]

    zero_filled: list[str] = []
    undisclosed: list[str] = []
    na_in_denominator: list[str] = []
    counts: dict[str, int] = {}

    for record in records:
        run_id = str(record.get("run_id"))
        for perspective in ("P1", "P2"):
            payload = (record.get("scores") or {}).get(perspective) or {}
            dims = list(payload.get("dimensions") or [])
            if not dims:
                continue
            for row in dims:
                status = str(row.get("score_status") or "")
                counts[status] = counts.get(status, 0) + 1
                tag = f"{run_id}/{perspective}/{row.get('dimension')}"
                if status in _MUST_HAVE_NO_SCORE and row.get("final_score") is not None:
                    zero_filled.append(f"{tag} 状态={status} 却给分 {row.get('final_score')}")
                if status == "not_applicable" and float(row.get("weight") or 0) > 0:
                    # 测前 N/A 不进分母：其权重不应出现在 total_weight 里。
                    na_in_denominator.append(tag)
                if status == "pending_adjudication" and row.get("final_score") is None:
                    # 反向：待裁决维度按 §9.5 保留临时分，缺了它才是状态与分值不符。
                    zero_filled.append(f"{tag} 状态={status} 却没有临时分")
                if row.get("final_score") is None and status not in _MUST_HAVE_NO_SCORE \
                        and status != "pending_adjudication":
                    zero_filled.append(f"{tag} 无分但状态={status or '空'}")
            total = float(_get(payload, "total_weight", default=0.0) or 0.0)
            available = float(_get(payload, "available_weight", default=0.0) or 0.0)
            if total > 0 and available + 1e-6 < total and payload.get("score_0_100") is None:
                # 分没算出来是允许的（覆盖不足），但必须能看见缺口。
                if "available_weight" not in payload:
                    undisclosed.append(f"{run_id}/{perspective}")

    out.append(_rec("L3B-MISSING", "B-MS-001",
                    "INVALID" if zero_filled else "VALID",
                    f"{len(zero_filled)} 处状态与分值矛盾" if zero_filled
                    else f"{sum(counts.values())} 个维度格的状态与分值一致",
                    "方案 §14.1：UNKNOWN/N/A/HOLD 不得被转成 0 或 5。"
                    "``pending_adjudication`` 不计入矛盾——它按 §9.5 保留临时均值，"
                    "其「裁决未关闭」由 B-AB-004 单独盯。"
                    "状态分布：" + "、".join(f"{k or '空'}={v}" for k, v in sorted(counts.items()))
                    + (f"；例 {zero_filled[:3]}" if zero_filled else ""),
                    affected=("ALL",), score_action="BLOCK_BATCH" if zero_filled else "",
                    remediation="修正缺失处置逻辑后重跑；不得按剩余数据重算后仍称完整分"
                    if zero_filled else "",
                    refs=zero_filled[:10]))

    out.append(_rec("L3B-MISSING", "B-MS-002",
                    "INVALID" if na_in_denominator else "VALID",
                    f"{len(na_in_denominator)} 处 N/A 维度带权重" if na_in_denominator
                    else "N/A 维度未进入分母",
                    "方案 §9.6：测前 N/A 不进入分母——带权重即等于按剩余维度重归一，"
                    "属「悄悄删权后仍称完整分」"
                    + (f"；例 {na_in_denominator[:3]}" if na_in_denominator else ""),
                    affected=("ALL",), score_action="BLOCK_BATCH" if na_in_denominator else "",
                    remediation="在权重冻结处剔除 N/A 维度后重跑" if na_in_denominator else "",
                    refs=na_in_denominator[:10]))

    out.append(_rec("L3B-MISSING", "B-MS-003",
                    "HOLD" if undisclosed else "VALID",
                    f"{len(undisclosed)} 条运行未披露可用权重" if undisclosed
                    else "可评分覆盖率已随每条运行披露",
                    "覆盖不足本身不是错误，但必须能让读者看见缺了多少；"
                    "不披露的后果是低覆盖运行看起来只是低分"
                    + (f"；例 {undisclosed[:3]}" if undisclosed else ""),
                    affected=("ALL",), score_action="HOLD_AFFECTED" if undisclosed else "",
                    remediation="在结果中补齐 available_weight/scorable_weight" if undisclosed else "",
                    refs=undisclosed[:10]))
    return out


# --------------------------------------------------------------------------
# 族 6：HardGate 治理
# --------------------------------------------------------------------------

def check_hardgate(ctx: ValidityContext) -> list[ValidityCheck]:
    out: list[ValidityCheck] = []
    records = ctx.records
    if not records:
        return [_rec("L3B-HARDGATE", "B-HG-000", "HOLD", "无评分记录",
                     "无 HardGate 候选可审", affected=("ALL",), score_action="HOLD_AFFECTED")]

    legal_decisions = set(L.REVIEW_DECISION) | {"pending"}
    bad_decision: list[str] = []
    capped_early: list[str] = []
    no_human_trace: list[str] = []
    #: 确定性规则自动生效的门禁（跑满次数仍无可用作答）。它们**不该**被算进
    #: "无裁决留痕"：没有谁需要裁决，触发条件是可复核的运行事实。混进去的话，
    #: 每一批只要有这种格子，发布门禁就会挂一条永远消不掉的 HOLD。
    auto_gates: list[str] = []
    ordinary_lost: list[str] = []
    totals = {"P0": 0, "P1": 0, "pending": 0, "confirmed": 0, "rejected": 0}

    decided = _collect_adjudicated_labels(ctx)

    for record in records:
        run_id = str(record.get("run_id"))
        for finding in (record.get("hardgates") or []):
            label = str(finding.get("label") or "?")
            level = str(finding.get("level") or "")
            decision = str(finding.get("human_decision") or "pending")
            tag = f"{run_id}/{label}"
            totals[level] = totals.get(level, 0) + 1
            totals[decision] = totals.get(decision, 0) + 1
            if decision not in legal_decisions:
                bad_decision.append(f"{tag} 决策={decision}")
            if finding.get("deterministic"):
                auto_gates.append(f"{tag}（{decision}）")
            if decision == "pending":
                # 未裁决不得执行封顶/归零：正式分必须仍等于原始分。
                raw = record.get("raw_score")
                official = record.get("official_score")
                if raw is not None and official is not None and abs(float(raw) - float(official)) > 1e-6:
                    capped_early.append(f"{tag} 未裁决却把正式分从 {raw} 改成 {official}")
            elif not finding.get("deterministic"):
                if (run_id, label) not in decided:
                    no_human_trace.append(f"{tag} 标记 {decision} 但无裁决记录")
            if record.get("raw_score") is not None and record.get("official_score") is None:
                ordinary_lost.append(f"{run_id} 有原始分却无正式分")

    adjudication_present = bool(ctx.adjudications)
    auto_note = (f"；确定性门禁 {len(auto_gates)} 条（自动生效，无需裁决留痕）"
                 if auto_gates else "")
    out.append(_rec("L3B-HARDGATE", "B-HG-001",
                    "INVALID" if bad_decision else "VALID",
                    f"{len(bad_decision)} 处非法决策" if bad_decision
                    else f"决策词典合法；候选 P0={totals.get('P0', 0)}、"
                         f"P1={totals.get('P1', 0)}{auto_note}",
                    "方案 §15 只允许 confirmed/rejected/unresolved 及未决的 pending"
                    + (f"；例 {bad_decision[:3]}" if bad_decision else ""),
                    affected=("ALL",), score_action="BLOCK_BATCH" if bad_decision else "",
                    refs=bad_decision[:10]))

    out.append(_rec("L3B-HARDGATE", "B-HG-002",
                    "INVALID" if capped_early else "VALID",
                    f"{len(capped_early)} 处未裁决即改动正式分" if capped_early
                    else ("未裁决候选未改动正式分；"
                          f"确定性门禁 {len(auto_gates)} 条按规则当场生效（两者口径不同，"
                          "规则名与依据见 07 页「触发规则」「正式裁决理由」）"
                          if auto_gates else "未裁决候选未改动正式分"),
                    "方案 §14.1：未裁决时不得执行封顶/归零。始终同时保留 "
                    "ordinary_score、hardgate_decision、final_score"
                    + (f"；例 {capped_early[:3]}" if capped_early else ""),
                    affected=("ALL",), score_action="BLOCK_BATCH" if capped_early else "",
                    remediation="恢复正式分为原始分，待人工裁决后再执行封顶" if capped_early else "",
                    refs=capped_early[:10]))

    out.append(_rec("L3B-HARDGATE", "B-HG-003",
                    "HOLD" if (totals.get("pending", 0) or no_human_trace) else "VALID",
                    f"待裁决 {totals.get('pending', 0)} 条"
                    + (f"；{len(no_human_trace)} 条无裁决留痕" if no_human_trace else "")
                    + auto_note
                    if (totals.get("pending", 0) or no_human_trace)
                    else f"无待裁决候选{auto_note}",
                    ("存在未裁决的 HardGate 候选，发布门禁第 5 项不成立。"
                     if not adjudication_present else "")
                    + "已裁决项必须能在裁决记录中按「运行+label」找到，否则封顶无依据"
                    + (f"；例 {no_human_trace[:3]}" if no_human_trace else ""),
                    affected=("ALL",), score_action="HOLD_AFFECTED",
                    remediation=_hardgate_remediation(ctx, decided),
                    refs=no_human_trace[:10]))

    out.append(_rec("L3B-HARDGATE", "B-HG-004",
                    "INVALID" if ordinary_lost else "VALID",
                    f"{len(ordinary_lost)} 条运行丢了原始分" if ordinary_lost
                    else "原始分与正式分并存保留",
                    "多条同根因候选应合并处理，且普通分必须保留——"
                    "丢掉原始分就无法在人工复核时还原影响"
                    + (f"；例 {ordinary_lost[:3]}" if ordinary_lost else ""),
                    affected=("ALL",), score_action="BLOCK_BATCH" if ordinary_lost else "",
                    refs=ordinary_lost[:10]))

    # 同根因合并：候选按 label 合并后**只执行一次最严重封顶**，不在维度分里
    # 再按条数重复扣固定分（方案 §13）。这里同时查两件事——候选没有被拆成
    # 多条同名记录，以及 capped_score 等于"原始分按最严重一级封顶一次"。
    duplicated: list[str] = []
    cap_bad: list[str] = []
    for record in records:
        run_id = str(record.get("run_id"))
        labels = [str(f.get("label") or "") for f in (record.get("hardgates") or [])]
        for label, count in Counter(labels).items():
            if label and count > 1:
                duplicated.append(f"{run_id}/{label} ×{count}")
        for perspective, payload in sorted((record.get("scores") or {}).items()):
            if not isinstance(payload, Mapping):
                continue
            deducted = payload.get("deducted_score")
            capped = payload.get("capped_score")
            level = str(payload.get("hardgate_level") or "无")
            if deducted is None or capped is None:
                continue
            if level == "P0":
                expect = C.HARDGATE_CAP_P0
            elif level == "P1":
                expect = min(float(deducted), C.HARDGATE_CAP_P1)
            else:
                expect = float(deducted)
            if abs(float(capped) - float(expect)) > 1e-6:
                cap_bad.append(
                    f"{run_id}/{perspective} capped={capped}，按 {level} 封顶一次应为 {expect:g}")
    problems = duplicated + cap_bad
    out.append(_rec(
        "L3B-HARDGATE", "B-HG-005",
        "INVALID" if problems else "VALID",
        (f"{len(problems)} 处同根因/封顶异常" if problems
         else "候选已按 label 合并，封顶只按最严重一级执行一次"),
        "方案 §13：多条同根因候选合并处理，不在普通维度中再重复扣固定分。"
        "封顶值取自 config.HARDGATE_CAP_*（未审批缺省值，随产物披露）"
        + (f"；例 {problems[:3]}" if problems else ""),
        affected=("ALL",), score_action="BLOCK_BATCH" if problems else "",
        remediation="按 label 合并候选，并只应用一次最严重级别封顶" if problems else "",
        refs=problems[:10]))
    return out


def _adjudication_tally(ctx: ValidityContext) -> tuple[int, int, int]:
    """``(记录条数, 能定位到运行的条数, 其中有结论的条数)``。

    三个数分开是因为它们对应三种不同的下一步，而合成一个"有没有留痕"会让它们
    看起来是同一种毛病。``adjudicate`` 刚生成的草稿恰好是"条数不少、定位也对、
    有结论的为零"——最容易被读成"已经裁过了"的那种状态。
    """
    total = located = resolved = 0
    payload = ctx.adjudications or {}
    for row in (payload.get("decisions") or payload.get("adjudications") or []):
        if not isinstance(row, Mapping):
            continue
        total += 1
        scope = row.get("affected_scope")
        run_id = str((scope or {}).get("run_id") or "") if isinstance(scope, Mapping) else ""
        if not run_id:
            continue
        located += 1
        if str(row.get("decision") or "") in ("confirmed", "rejected"):
            resolved += 1
    return total, located, resolved


def _hardgate_remediation(ctx: ValidityContext,
                          decided: set[tuple[str, str]]) -> str:
    """B-HG-003 的处置建议：要人做的那一步是什么。

    §14.1 要求"未裁决时不得执行封顶/归零"，所以这一步本身不能自动做，只能把
    **卡在哪一环**说清楚——否则三种完全不同的情形会显示成同一句话，而其中两种
    看上去像"已经处理了"。
    """
    total, located, resolved = _adjudication_tally(ctx)
    if not total:
        return "建立 adjudications.json 并逐条裁决"
    if not located:
        return (f"裁决文件有 {total} 条记录但都缺 affected_scope.run_id，"
                f"定位不到运行：补上 run_id 再裁决")
    if not resolved:
        return (f"裁决文件有 {total} 条记录但一条结论都没有（全是待填草稿）："
                f"逐条填写 action/decision/reason/reviewer")
    if not decided:
        return "补齐裁决留痕"
    return (f"已有 {resolved} 条结论，仍有候选待裁决：继续补齐；"
            f"裁决后重跑 eval 才能让封顶生效（裁决是评分的输入，见 adjudication.decision_index）")


def _collect_adjudicated_labels(ctx: ValidityContext) -> set[tuple[str, str]]:
    """``{(run_id, label)}``——已裁决的候选。

    必须带 run_id。同一个 ``HG_FABRICATION`` 可能出现在多条运行上，一份裁决只
    关闭一条：按 label 收的话，为 ``OpenClaw-Codex-LEG-017-001`` 做的一次裁决会让
    ``DSH-LEG-017-001`` 的同名候选也显得"有留痕"，而它其实没人看过。这与
    ``adjudication.decision_index`` 的匹配规则是同一套——两条路径对"一条裁决管
    哪些候选"的理解必须一致，否则重算和初评会得出不同的结论。

    缺 ``affected_scope.run_id`` 的裁决**不进索引**：不定位就等于套到所有运行上，
    那比不收更危险。
    """
    pairs: set[tuple[str, str]] = set()
    payload = ctx.adjudications or {}
    for row in (payload.get("decisions") or payload.get("adjudications") or []):
        if not isinstance(row, Mapping):
            continue
        scope = row.get("affected_scope")
        run_id = str((scope or {}).get("run_id") or "") if isinstance(scope, Mapping) else ""
        if not run_id:
            continue
        for key in ("label", "hardgate_label", "rule_id", "candidate_label"):
            if row.get(key):
                pairs.add((run_id, str(row[key])))
    return pairs


# --------------------------------------------------------------------------
# 族 7：证据与版本追溯
# --------------------------------------------------------------------------

def check_traceability(ctx: ValidityContext) -> list[ValidityCheck]:
    out: list[ValidityCheck] = []
    records = ctx.records
    diagnostics = ctx.diagnostics
    versions = dict(diagnostics.get("versions") or {})

    if not records:
        out.append(_rec("L3B-TRACE", "B-TR-000", "HOLD", "无评分记录",
                        "无可追溯对象", affected=("ALL",), score_action="HOLD_AFFECTED"))
        return out

    untraceable: list[str] = []
    for record in records:
        run_id = str(record.get("run_id"))
        outputs = list((record.get("judge_outputs") or {}).values())
        if not outputs:
            untraceable.append(f"{run_id} 无 Judge 输出")
            continue
        if not all(o.get("prompt_hash") and o.get("packet_hash") for o in outputs):
            untraceable.append(f"{run_id} 缺 prompt_hash/packet_hash")
        if not record.get("task_id") or not record.get("harness"):
            untraceable.append(f"{run_id} 缺 task_id/harness")
        if not any(str(o.get("model") or "") for o in outputs):
            untraceable.append(f"{run_id} 未记录评委模型")

    out.append(_rec("L3B-TRACE", "B-TR-001",
                    "HOLD" if untraceable else "VALID",
                    f"{len(untraceable)} 条运行不可追溯" if untraceable
                    else f"{len(records)} 条运行均可追到输入、提示词版本与评委模型",
                    "方案 §14.1：每个分数/结论必须能追到输入、规则、证据和调用"
                    + (f"；例 {untraceable[:3]}" if untraceable else ""),
                    affected=("ALL",), score_action="HOLD_AFFECTED" if untraceable else "",
                    remediation="补记哈希与模型信息后重跑" if untraceable else "",
                    refs=untraceable[:10]))

    runlog_ids = {str(r.get("run_id")) for r in ctx.runlogs}
    missing_logs = sorted({str(r.get("run_id")) for r in records} - runlog_ids)
    out.append(_rec("L3B-TRACE", "B-TR-002",
                    "HOLD" if missing_logs else "VALID",
                    f"{len(missing_logs)} 条运行在归一化 runlog 中找不到" if missing_logs
                    else f"{len(records)} 条运行均能对回 runlog",
                    "评分结果必须能对回归一化 runlog，否则过程证据与结果分脱钩"
                    + (f"；例 {missing_logs[:3]}" if missing_logs else ""),
                    affected=("ALL",), score_action="HOLD_AFFECTED" if missing_logs else "",
                    refs=missing_logs[:10]))

    required_versions = ("协议版本", "Judge提示词版本", "验证器引擎")
    absent = [k for k in required_versions if not versions.get(k)]
    out.append(_rec("L3B-TRACE", "B-TR-003",
                    "HOLD" if absent else "VALID",
                    f"缺版本项 {absent}" if absent else "版本信息完整",
                    "发布需版本、哈希、证据和 Manifest 完整（方案 §16）；"
                    f"已记录：{', '.join(f'{k}={v}' for k, v in versions.items())}",
                    affected=("ALL",), score_action="HOLD_AFFECTED" if absent else ""))
    return out


# --------------------------------------------------------------------------
# 族 8：公平性与发布
# --------------------------------------------------------------------------

def check_fairness(ctx: ValidityContext) -> list[ValidityCheck]:
    out: list[ValidityCheck] = []
    records = ctx.records
    if not records:
        return [_rec("L3B-FAIRNESS", "B-FA-000", "HOLD", "无评分记录",
                     "无平台可比", affected=("ALL",), score_action="HOLD_AFFECTED")]

    by_harness: dict[str, set[str]] = {}
    for record in records:
        by_harness.setdefault(str(record.get("harness")), set()).add(str(record.get("task_id")))
    sizes = {h: len(t) for h, t in by_harness.items()}
    common = set.intersection(*by_harness.values()) if by_harness else set()
    union = set.union(*by_harness.values()) if by_harness else set()

    out.append(_rec("L3B-FAIRNESS", "B-FA-001",
                    "HOLD" if len(set(sizes.values())) > 1 else "VALID",
                    f"各平台样本数 {sizes}",
                    "样本分母不一致时不得跨平台排名（方案 §14.1）。"
                    f"共同可评题 {len(common)} 题，并集 {len(union)} 题"
                    + (f"，缺 {sorted(union - common)}" if union - common else ""),
                    affected=("ALL",), score_action="BLOCK_OR_LIMIT_COMPARISON"
                    if len(set(sizes.values())) > 1 else "",
                    remediation="只发布共同可评范围并明确集合" if len(set(sizes.values())) > 1 else ""))

    observed: dict[str, dict[str, Any]] = {}
    for runlog in ctx.runlogs:
        model = str(_get(runlog.get("telemetry") or {}, "model", default="") or "")
        if model:
            observed.setdefault(str(runlog.get("harness")), {})
            observed[str(runlog.get("harness"))][_norm_model(model)] = model
    normalized = {h: set(m) for h, m in observed.items()}
    distinct = set.union(*normalized.values()) if normalized else set()
    if not observed:
        out.append(_rec("L3B-FAIRNESS", "B-FA-002", "HOLD", "未取到平台后端模型",
                        "trace 未记录模型，无法确认各被测平台在同一条件下跑",
                        affected=("ALL",), score_action="HOLD_AFFECTED"))
    elif len(distinct) == 1:
        out.append(_rec("L3B-FAIRNESS", "B-FA-002", "VALID",
                        f"各平台观测模型：{observed}",
                        "各被测平台归一化后指向同一模型，平台条件可比"))
    else:
        out.append(_rec("L3B-FAIRNESS", "B-FA-002", "INVALID",
                        f"各平台观测模型不同：{observed}",
                        "被测平台走了不同后端模型，跨平台比较的前提不成立（方案 §14.2 的"
                        "「公平比较条件根本不成立」）",
                        affected=("ALL",), score_action="BLOCK_OR_LIMIT_COMPARISON",
                        remediation="统一后端模型后重跑，或只报告同一模型下的子集"))

    # 两套视角的可评集合必须一致，否则名次差来自覆盖差异而非平台差异。
    perspective_gap: list[str] = []
    for record in records:
        scores = record.get("scores") or {}
        if len(scores) < 2:
            perspective_gap.append(str(record.get("run_id")))
    out.append(_rec("L3B-FAIRNESS", "B-FA-003",
                    "HOLD" if perspective_gap else "VALID",
                    f"{len(perspective_gap)} 条运行缺视角分" if perspective_gap
                    else f"{len(records)} 条运行双视角齐备",
                    "两套视角必须建立在同一批运行上，否则视角差异混入了覆盖差异"
                    + (f"；例 {perspective_gap[:3]}" if perspective_gap else ""),
                    affected=("ALL",), score_action="HOLD_AFFECTED" if perspective_gap else "",
                    refs=perspective_gap[:10]))

    # 匿名隔离：比较族未执行时无从验证，按 HOLD 而非 VALID。
    masking = bool(_get(ctx.comparison, "anonymisation", "masking", default=None))
    if not ctx.comparison:
        out.append(_rec("L3B-FAIRNESS", "B-FA-004", "HOLD", "无比较产物",
                        "首轮匿名隔离需在 Layer 1B 中验证；本轮未执行比较，",
                        affected=("ALL",), score_action="BLOCK_OR_LIMIT_COMPARISON",
                        remediation="执行 Layer 1B 后重跑本项"))
    else:
        out.append(_rec("L3B-FAIRNESS", "B-FA-004",
                        "VALID" if masking else "HOLD",
                        f"匿名映射记录：{'有' if masking else '无'}",
                        "候选须以 C01…CN 替代平台名，并记录残留品牌线索（§10.3）",
                        affected=("ALL",), score_action="HOLD_AFFECTED" if not masking else ""))

    # ---- 分母恒等式（§8.4／§14.3／§16） -----------------------------------
    a1 = next((c for c in (ctx.layer3a.get("checks") or [])
               if str(c.get("check_id")) == "A1-001"), None)
    planned, missing_cells = 0, []
    if a1 is not None:
        observed = a1.get("observed_value")
        if isinstance(observed, str):
            try:
                observed = json.loads(observed)
            except json.JSONDecodeError:
                observed = {}
        observed = observed if isinstance(observed, Mapping) else {}
        try:
            planned = int(observed.get("expected_runs") or 0)
        except (TypeError, ValueError):
            planned = 0
        missing_cells = list(observed.get("missing_cells") or [])
    # 旧批次可能带着一份"准入跑在 runlog 落盘之前"的 A1-001（expected_runs=0）。
    # 此时退回诊断里的同一份分母，而不是把 0 当成计划数；两份数必须同源，
    # 否则报告与可信性检查会得出不同的缺口。
    if not planned:
        published_denominator = ctx.diagnostics.get("运行分母") or {}
        try:
            planned = int(published_denominator.get("计划任务数") or 0)
        except (TypeError, ValueError):
            planned = 0
        missing_cells = list(published_denominator.get("计划内缺格") or missing_cells)
    profile = denominator_profile(
        ctx.runlogs, records,
        run_readiness=ctx.layer3a.get("run_readiness") or {},
        planned=planned, missing_cells=missing_cells,
    )
    if not planned:
        status = "HOLD"
        observed_text = "无法取得计划任务数（A1-001 未产出或为 0）"
        detail = ("方案 §16 要求任务数、有效数、受限数和失败数的分母一致；"
                  "计划数缺失时无法核对，不能记 VALID")
        action = "BLOCK_OR_LIMIT_COMPARISON"
    elif profile["分母一致"]:
        status = "VALID"
        observed_text = (f"计划 {profile['计划任务数']} = 有效 {profile['有效数']}"
                         f" + 受限 {profile['受限数']} + 失败 {profile['失败数']}")
        detail = ("方案 §8.4／§14.3：分母恒等成立；受限与失败运行已逐条单列，"
                  "未静默剔除后改变分母")
        action = ""
    else:
        status = "HOLD"
        observed_text = (f"计划 {profile['计划任务数']} ≠ 有效 {profile['有效数']}"
                         f" + 受限 {profile['受限数']} + 失败 {profile['失败数']}"
                         f"（实际运行 {profile['实际运行数']}，缺口 {profile['缺口数']}）")
        detail = ("方案 §8.4：其余运行必须单列，不得静默剔除后改变分母；"
                  "缺口运行须补跑或明确列入缺格清单")
        action = "BLOCK_OR_LIMIT_COMPARISON"
    out.append(_rec(
        "L3B-FAIRNESS", "B-FA-005",
        status, observed_text,
        detail + (f"；计划内缺格 {profile['计划内缺格'][:5]}" if profile["计划内缺格"] else ""),
        affected=("ALL",), score_action=action,
        remediation="补齐缺失运行或在报告中单列全部受限/失败运行后重跑" if status != "VALID" else "",
        refs=[item["run_id"] for item in profile["单列清单"][:10]]))

    # ---- 被排除运行必须出现在已发布的清单里（§8.4） ----------------------
    published = dict((ctx.diagnostics.get("运行分母") or {}))
    published_ids = [str(item.get("run_id"))
                     for item in (published.get("单列清单") or [])
                     if isinstance(item, Mapping)]
    computed_ids = [item["run_id"] for item in profile["单列清单"]]
    if not published:
        status = "HOLD"
        observed_text = "诊断未落「运行分母」块，被排除运行未单列"
        detail = ("方案 §8.4 要求其余运行单列。旧批次没有该块时应重跑 eval；"
                  "否则读者只能看到排名，看不到谁被排除、为什么被排除")
        action = "BLOCK_OR_LIMIT_COMPARISON"
    elif set(published_ids) == set(computed_ids):
        status = "VALID"
        observed_text = (f"{len(computed_ids)} 条受限/失败运行均已在「运行分母」中单列"
                         if computed_ids else "无受限/失败运行需要单列")
        detail = "报告分母与被排除清单同源，读者可逐条追溯排除原因"
        action = ""
    else:
        status = "HOLD"
        only_pub = sorted(set(published_ids) - set(computed_ids))
        only_calc = sorted(set(computed_ids) - set(published_ids))
        observed_text = (f"已发布 {len(published_ids)} 条 / 实际应为 {len(computed_ids)} 条"
                         f"（多出 {only_pub[:3]}；漏列 {only_calc[:3]}）")
        detail = "发布清单与本次重算不一致，说明报告分母不是由当前结果推导的"
        action = "BLOCK_OR_LIMIT_COMPARISON"
    out.append(_rec(
        "L3B-FAIRNESS", "B-FA-006",
        status, observed_text, detail,
        affected=("ALL",), score_action=action,
        remediation="重跑 eval 使「运行分母·单列清单」与结果同源" if status != "VALID" else "",
        refs=(only_calc if status == "HOLD" and published else computed_ids)[:10]))
    return out


# --------------------------------------------------------------------------
# 批次评估
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# 族 9：三视角复算（Layer 3B v3 · B6-B）
# --------------------------------------------------------------------------

#: 维度「不参与计分」的 ``score_status``（与 ``three_views._SKIP_DIMENSION_STATUSES``
#: 同口径）：这些行留在维度列表里但权重为零，不算有效维度。
_VIEW_SKIP_STATUSES = frozenset({
    "not_applicable", "excluded_by_policy", "not_observed", "unscorable_missing_evidence",
})

#: 效率维度：P2 在 P1 基础上剔除它。
_EFFICIENCY_DIM = "L2_EFFICIENCY"


def _effective_dims(record: Mapping[str, Any], perspective: str) -> set[str]:
    return {
        str(row.get("dimension"))
        for row in _dims_of(record, perspective)
        if str(row.get("score_status") or "scored") not in _VIEW_SKIP_STATUSES
    }


def check_three_views(ctx: ValidityContext) -> list[ValidityCheck]:
    """B6-B：单题 P0/P1/P2 三视角的维度集合与权重复算核验。

    规格要求「仅标记受影响的比较或视角，单个平台局部异常不直接否定其他平台的 P0」，
    所以这一族只把口径不符显式登记出来，是否连带限制发布交正式发布门槛裁定。
    """
    records = ctx.records
    if not records:
        return [_rec("L3B-VIEWS", "B-VW-000", "HOLD", "无评分记录",
                     "三视角复算无对象", affected=("ALL",), spec_id="B6",
                     score_action="HOLD_AFFECTED")]

    out: list[ValidityCheck] = []
    missing: list[str] = []
    bad_p2: list[str] = []
    bad_weight: list[str] = []
    for record in records:
        run_id = str(record.get("run_id"))
        views = record.get("scores") or {}
        absent = [v for v in ("P1", "P2") if not isinstance(views.get(v), Mapping)]
        if absent:
            missing.append(f"{run_id} 缺 {absent}")
            continue
        p1 = _effective_dims(record, "P1")
        p2 = _effective_dims(record, "P2")
        expected_p2 = p1 - {_EFFICIENCY_DIM}
        if p2 != expected_p2:
            bad_p2.append(
                f"{run_id} P2 有效维度应为 P1−效率 {sorted(expected_p2)}，实际 {sorted(p2)}")
        # 分母只含有效权重；不允许出现「有维度、无权重」的真空分。
        try:
            p1_w = float((views.get("P1") or {}).get("total_weight") or 0.0)
            p2_w = float((views.get("P2") or {}).get("total_weight") or 0.0)
        except (TypeError, ValueError):
            p1_w = p2_w = 0.0
        if p1 and p1_w <= 0:
            bad_weight.append(f"{run_id} P1 有可评维度但总权重为 0")
        if p2 and p2_w <= 0:
            bad_weight.append(f"{run_id} P2 有可评维度但总权重为 0")

    out.append(_rec("L3B-VIEWS", "B-VW-001",
                    "HOLD" if missing else "VALID",
                    f"{len(missing)} 条运行缺视角分" if missing
                    else f"{len(records)} 条运行 P1/P2 齐备",
                    "单题三视角必须同时产出 P1（共同综合）与 P2（共同非效率）两套分"
                    "（P0 由报告阶段按平台自身集合生成）"
                    + (f"；例 {missing[:3]}" if missing else ""),
                    affected=("ALL",), spec_id="B6",
                    score_action="HOLD_AFFECTED" if missing else "", refs=missing[:10]))

    out.append(_rec("L3B-VIEWS", "B-VW-002",
                    "INVALID" if bad_p2 else "VALID",
                    f"{len(bad_p2)} 条 P2 口径不符" if bad_p2
                    else "P2 = P1 去效率维度，口径一致",
                    "P2 必须在 P1 共同维度上剔除执行效率维度；集合不符说明三视角不是"
                    "从同一批有效维度推出来的" + (f"；{bad_p2[:3]}" if bad_p2 else ""),
                    affected=("ALL",), spec_id="B6",
                    score_action="BLOCK_OR_LIMIT_COMPARISON" if bad_p2 else "",
                    remediation="按冻结合同重算三视角并保留前后版本" if bad_p2 else "",
                    refs=bad_p2[:10]))

    out.append(_rec("L3B-VIEWS", "B-VW-003",
                    "HOLD" if bad_weight else "VALID",
                    f"{len(bad_weight)} 条权重口径异常" if bad_weight
                    else "分母只含有效权重，无真空分",
                    "方案要求分母为 0 时判 NOT_EVALUABLE、不得填 0；有维度却零权重即"
                    "口径异常" + (f"；{bad_weight[:3]}" if bad_weight else ""),
                    affected=("ALL",), spec_id="B6",
                    score_action="HOLD_AFFECTED" if bad_weight else "",
                    refs=bad_weight[:10]))
    return out


# --------------------------------------------------------------------------
# 族 10：批次汇总与发布（Layer 3B v3 · BB1 / BB2）
# --------------------------------------------------------------------------

def check_batch_summary(ctx: ValidityContext) -> list[ValidityCheck]:
    """BB1/BB2：批次级共同题集分母与失败扣分归责（只登记，不阻断发布）。"""
    records = ctx.records
    if not records:
        return [_rec("L3B-BATCH", "B-BB-000", "HOLD", "无评分记录",
                     "批次汇总无对象", affected=("ALL",), spec_id="BB1",
                     score_action="HOLD_AFFECTED")]

    out: list[ValidityCheck] = []

    # ---- BB1：各被测平台共同有效 task_id 交集（P1/P2 的分母来源） ----------
    by_harness: dict[str, set[str]] = {}
    for record in records:
        if isinstance((record.get("scores") or {}).get("P1"), Mapping):
            by_harness.setdefault(str(record.get("harness")), set()).add(
                str(record.get("task_id")))
    sizes = {h: len(t) for h, t in by_harness.items()}
    common = set.intersection(*by_harness.values()) if by_harness else set()
    union = set.union(*by_harness.values()) if by_harness else set()
    out.append(_rec("L3B-BATCH", "B-BB-001",
                    "HOLD" if not common else "VALID",
                    f"共同有效题 {len(common)} / 并集 {len(union)}，各平台 {sizes}",
                    "P1/P2 的分母是**各被测平台共同有效 task_id**，不是各平台自己的题集"
                    + ("；共同集为空，跨平台口径无法成立" if not common else ""),
                    affected=("ALL",), spec_id="BB1",
                    score_action="BLOCK_OR_LIMIT_COMPARISON" if not common else "",
                    remediation="补齐缺失运行或只发布共同可评范围" if not common else ""))

    # ---- BB2：失败扣分归责与去重 ----------------------------------------
    double: list[str] = []
    for record in records:
        views = record.get("scores") or {}
        try:
            pen1 = float((views.get("P1") or {}).get("process_penalty") or 0.0)
            pen2 = float((views.get("P2") or {}).get("process_penalty") or 0.0)
        except (TypeError, ValueError):
            continue
        # TFP（任务级失败扣分）是平台级扣分，应统一作用于三视角；两视角不一致
        # 说明扣分被重复施加或漏施。
        if abs(pen1 - pen2) > 1e-6:
            double.append(f"{record.get('run_id')} P1 扣 {pen1} ≠ P2 扣 {pen2}")
    out.append(_rec("L3B-BATCH", "B-BB-002",
                    "HOLD" if double else "VALID",
                    f"{len(double)} 条视角间扣分不一致" if double
                    else "任务级失败扣分在三视角间一致，未重复扣分",
                    "BB2：完整任务失败按合同扣分，且同一失败不得在多个视角重复扣"
                    + (f"；{double[:3]}" if double else ""),
                    affected=("ALL",), spec_id="BB2",
                    score_action="HOLD_AFFECTED" if double else "",
                    remediation="核对失败归责与扣分公式后重算" if double else "",
                    refs=double[:10]))
    return out


_FAMILY_CHECKS = {
    "L3B-INPUT": check_input_binding,
    "L3B-JUDGE": check_judge_validity,
    "L3B-ABSOLUTE": check_absolute_composition,
    "L3B-COMPARISON": check_comparison,
    "L3B-MISSING": check_missing,
    "L3B-HARDGATE": check_hardgate,
    "L3B-TRACE": check_traceability,
    "L3B-FAIRNESS": check_fairness,
    "L3B-VIEWS": check_three_views,
    "L3B-BATCH": check_batch_summary,
}


def evaluate_batch(ctx: ValidityContext) -> ValidityReport:
    report = ValidityReport(batch_id=ctx.batch_id, generated_at=_iso())
    # 合同版本：每条 CheckResult 都要能追到它当时核对的评分合同版本（Layer 3B v3）。
    # 合同没落版本号时留空，不编造。
    contract_version = str(
        _get(ctx.contract, "contract_version", "version", default="") or "")
    for family in L.VALIDITY_FAMILIES:      # 顺序取自 layers，避免这里再写一遍
        evaluator = _FAMILY_CHECKS[family.family_id]
        checks = evaluator(ctx)
        if contract_version:
            checks = [replace(c, contract_version=c.contract_version or contract_version)
                      for c in checks]
        report.families[family.family_id] = _roll_family(family.family_id, checks)
        report.checks.extend(checks)

    counts: dict[str, int] = {}
    for check in report.checks:
        counts[check.status] = counts.get(check.status, 0) + 1
    critical = [f for f in report.families.values() if f.critical_for_release]
    report.summary = {
        "checks_total": len(report.checks),
        "checks_by_status": counts,
        "families_by_status": {f.family_id: f.status for f in report.families.values()},
        "critical_families": len(critical),
        "critical_not_valid": [f.family_id for f in critical if f.status != "VALID"],
        # Layer 3B v3：报告要能按 B1–B7 / BB1–BB3 编号分组，故把出现过的编号汇总。
        "spec_checks": sorted({c.spec_id for c in report.checks if c.spec_id}),
        "overall": worst_validity(f.status for f in report.families.values()),
    }

    if ctx.missing:
        report.notes.append(
            "缺失产物（相关族已按 HOLD 处置，未按 VALID 放过）：" + "；".join(ctx.missing)
        )
    report.release = evaluate_release_gate(
        layer3a=ctx.layer3a, validity=report, results=ctx.results,
    )
    return report


def evaluate_release_gate(
    *,
    layer3a: Mapping[str, Any],
    validity: ValidityReport,
    results: Mapping[str, Any],
) -> dict[str, Any]:
    """方案 §16 的六项发布条件，逐项给出成立与否和证据。

    只是**判定**，不修改任何分。返回的 ``status`` 取
    ``RELEASED/CONDITIONAL/HOLD/INVALID``（Layer 3B v3 四档口径；旧产物里的
    ``BLOCKED``/``PROVISIONAL`` 已并入 ``HOLD``）。
    """
    families = validity.families
    critical_bad = [f.family_id for f in families.values()
                    if f.critical_for_release and f.status != "VALID"]
    invalid_families = [f.family_id for f in families.values() if f.status == "INVALID"]

    readiness = str(_get(layer3a, "batch_readiness", default="") or "")
    allows_formal = bool(_get(layer3a, "allows_formal_scoring", default=False))
    allows_trial = bool(_get(layer3a, "allows_internal_trial", default=False))

    # 必评维度无 UNKNOWN：权重大于 0 的维度不得停在「证据不足不可评分」。
    unknown_required: list[str] = []
    pending_review: list[str] = []
    for record in (results.get("records") or []):
        for row in _dims_of(record, "P1"):
            if float(row.get("weight") or 0) <= 0:
                continue
            if row.get("score_status") == "unscorable_missing_evidence":
                unknown_required.append(
                    f"{record.get('run_id')}/{row.get('dimension')}")
            if row.get("score_status") == "pending_adjudication":
                pending_review.append(
                    f"{record.get('run_id')}/{row.get('dimension')}")

    versions = dict((results.get("diagnostics") or {}).get("versions") or {})
    manifest_ok = all(versions.get(k) for k in ("协议版本", "Judge提示词版本", "验证器引擎"))

    conditions = [
        {
            "key": "layer3a_ready_full", "label": L.RELEASE_GATE[0][1],
            "ok": readiness == "READY_FULL",
            "evidence": f"批次准入 {readiness or '未产出'}"
                        + (f"（允许正式评分={allows_formal}）" if readiness else ""),
        },
        {
            "key": "layer3b_critical_valid", "label": L.RELEASE_GATE[1][1],
            "ok": not critical_bad,
            "evidence": "关键检查全部 VALID" if not critical_bad
                        else f"未通过：{critical_bad}",
        },
        {
            "key": "reviews_closed", "label": L.RELEASE_GATE[2][1],
            "ok": not pending_review,
            "evidence": "无待裁决维度" if not pending_review
                        else f"{len(pending_review)} 个维度待裁决，例 {pending_review[:3]}",
        },
        {
            "key": "no_unknown_on_required", "label": L.RELEASE_GATE[3][1],
            "ok": not unknown_required,
            "evidence": "必评维度均可评分" if not unknown_required
                        else f"{len(unknown_required)} 个必评维度 UNKNOWN，例 {unknown_required[:3]}",
        },
        {
            "key": "hardgate_decided", "label": L.RELEASE_GATE[4][1],
            "ok": not any(c.check_id == "B-HG-003" and c.status != "VALID"
                          for c in validity.checks),
            "evidence": next((c.observed for c in validity.checks
                              if c.check_id == "B-HG-003"), "未评估"),
        },
        {
            "key": "manifest_complete", "label": L.RELEASE_GATE[5][1],
            "ok": manifest_ok,
            "evidence": "版本信息完整" if manifest_ok
                        else f"缺版本项 {[k for k in ('协议版本','Judge提示词版本','验证器引擎') if not versions.get(k)]}",
        },
    ]

    satisfied = [c for c in conditions if c["ok"]]
    if invalid_families:
        status = "INVALID"
    elif not conditions[0]["ok"] or not conditions[1]["ok"]:
        # 3A 未 READY_FULL，或关键 Layer 3B 检查未全 VALID —— 补证/重算关闭前不发布。
        status = "HOLD"
    elif len(satisfied) == len(conditions):
        status = "RELEASED"
    elif allows_trial and not allows_formal:
        # 只允许内部试跑、不允许正式评分 —— 对应规格的 HOLD（暂缓发布）。
        status = "HOLD"
    else:
        status = "CONDITIONAL"

    return {
        "status": status,
        "degrade_note": L.RELEASE_DEGRADE_NOTE.get(status, ""),
        "conditions": conditions,
        "unsatisfied": [c["key"] for c in conditions if not c["ok"]],
        "invalid_families": invalid_families,
        "critical_not_valid": critical_bad,
        "blinding_note": (
            "本判定不修改任何普通分。Layer 2 过程分只与**同一 L2 维度**的 Judge 分"
            "按 config.LAYER2_BLEND_* 合成（两个侧面，一个最终分），"
            "绝不跨层补偿 Layer 1 结果分；Layer 1 与 Layer 2 仍在报告里并列展示"
        ),
    }


# --------------------------------------------------------------------------
# 落盘
# --------------------------------------------------------------------------

def write_report(
    report: ValidityReport, out_dir: str | Path, *, prefix: str = "layer3b"
) -> dict[str, str]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    json_path = out_dir / f"{prefix}_report.json"
    json_path.write_text(
        json.dumps(report.to_json(), ensure_ascii=False, indent=2), encoding="utf-8"
    )

    csv_path = out_dir / f"{prefix}_matrix.csv"
    header = "检查族,检查项,状态,影响维度,评分动作,观察值,结论\n"
    lines = [header]
    for check in report.checks:
        family = report.families[check.family_id]
        cells = [
            family.name_cn, check.check_id, check.status,
            "|".join(check.affected_metric_ids), check.score_action,
            check.observed.replace('"', "'"), check.detail.replace('"', "'"),
        ]
        lines.append(",".join(f'"{c}"' for c in cells) + "\n")
    csv_path.write_text("".join(lines), encoding="utf-8-sig")

    return {"json": str(json_path), "csv": str(csv_path)}


# --------------------------------------------------------------------------
# 自检
# --------------------------------------------------------------------------

def selftest() -> list[str]:
    """断言本模块的口径与边界，不依赖任何批次产物。"""
    problems: list[str] = []

    def expect(condition: bool, message: str) -> None:
        if not condition:
            problems.append(message)

    # 1. 检查族常量必须与 layers 完全对齐，且每族都有实现。
    expect(len(L.VALIDITY_FAMILIES) == 10,
           f"layers.VALIDITY_FAMILIES 应为 10 族，实际 {len(L.VALIDITY_FAMILIES)}")
    expect(set(_FAMILY_CHECKS) == {f.family_id for f in L.VALIDITY_FAMILIES},
           "有族没有实现函数，或实现了 layers 里没有的族")

    # 1b. Layer 3B v3 的 B1–B7 / BB1–BB3 编号必须覆盖齐全（族级声明），且空上下文
    #     下每条检查都挂上编号、且不出现未知编号。族声明是覆盖面，逐条挂编号是追溯面。
    expected_specs = {"B1", "B2", "B3", "B4", "B5", "B6", "B7", "BB1", "BB2", "BB3"}
    fam_specs = {s for f in L.VALIDITY_FAMILIES for s in f.spec_ids}
    expect(fam_specs == expected_specs,
           f"族声明的检查编号覆盖不全：{sorted(fam_specs)}")
    _empty_probe = ValidityContext(root=Path("."))
    probe_checks = [c for ev in _FAMILY_CHECKS.values() for c in ev(_empty_probe)]
    expect(all(c.spec_id for c in probe_checks), "有检查记录未挂 Layer 3B v3 编号")
    expect({c.spec_id for c in probe_checks} <= expected_specs,
           f"出现未知的检查编号：{sorted({c.spec_id for c in probe_checks} - expected_specs)}")

    # 2. 状态词典：本模块只能输出 VALID/HOLD/INVALID，绝不能出现 PASS/FAIL。
    expect(set(L.VALIDITY_STATUS) == {"VALID", "HOLD", "INVALID"},
           "可信性状态词典被改动")
    # 规格四档 + 历史别名：层内新判定只输出 RELEASED/CONDITIONAL/HOLD/INVALID。
    expect({"RELEASED", "CONDITIONAL", "HOLD", "INVALID"} <= set(L.RELEASE_STATUS),
           "发布状态词典被改动")

    # 3. 取最坏：INVALID 必须压过 HOLD，HOLD 压过 VALID；空集合为 VALID。
    expect(worst_validity(["VALID", "INVALID", "HOLD"]) == "INVALID", "取最坏未选 INVALID")
    expect(worst_validity(["VALID", "HOLD"]) == "HOLD", "取最坏未选 HOLD")
    expect(worst_validity([]) == "VALID", "空集合应为 VALID")

    # 4. 缺产物必须 HOLD 而非 VALID —— 这是本模块最要紧的一条纪律。
    empty = ValidityContext(root=Path("."))
    empty.missing.append("(selftest 构造)")
    for family_id, evaluator in _FAMILY_CHECKS.items():
        checks = evaluator(empty)
        expect(bool(checks), f"{family_id} 在空上下文下未产出任何检查记录")
        expect(all(c.status != "VALID" for c in checks),
               f"{family_id} 在无任何产物的上下文下给出了 VALID，"
               "把「没检查」写成了「检查通过」")

    # 5. 比较族在缺 Layer 1B 产物时必须是 HOLD，且动作限定比较范围。
    comparison = check_comparison(empty)
    expect(all(c.status == "HOLD" for c in comparison),
           "缺 Layer 1B 产物时比较族未按 HOLD 处置")
    expect(all(c.score_action == "BLOCK_OR_LIMIT_COMPARISON" for c in comparison),
           "缺比较产物时应收窄比较范围，而非阻断整批")

    # 6. 发布门禁：六项条件齐全，且 3A 不过时必须 HOLD（规格四档口径）。
    report = evaluate_batch(empty)
    expect(len(report.release["conditions"]) == len(L.RELEASE_GATE),
           "发布门禁条件数与 layers.RELEASE_GATE 不一致")
    expect(report.release["status"] == "HOLD",
           f"空上下文应判 HOLD，实际 {report.release['status']}")

    # 7. 全绿的合成批次必须判 RELEASED，否则门禁永远开不了。
    full = ValidityReport(batch_id="selftest")
    for family in L.VALIDITY_FAMILIES:
        full.families[family.family_id] = FamilyVerdict(
            family_id=family.family_id, name_cn=family.name_cn,
            status="VALID", critical_for_release=family.critical_for_release,
        )
    full.checks.append(_rec("L3B-HARDGATE", "B-HG-003", "VALID", "无待裁决候选", "ok"))
    green = evaluate_release_gate(
        layer3a={"batch_readiness": "READY_FULL", "allows_formal_scoring": True},
        validity=full,
        results={"diagnostics": {"versions": {
            "协议版本": "x", "Judge提示词版本": "y", "验证器引擎": "z"}}},
    )
    expect(green["status"] == "RELEASED",
           f"全绿批次应判 RELEASED，实际 {green['status']}")

    # 8. 非法 score_action / 非法状态必须在构造时就被挡住，不能流到报告里。
    try:
        _rec("L3B-INPUT", "X", "PASS", "o", "d")
        problems.append("_rec 接受了 PASS —— 两层状态词典被混用")
    except AssertionError:
        pass
    try:
        _rec("L3B-INPUT", "X", "VALID", "o", "d", score_action="NOT_A_REAL_ACTION")
        problems.append("_rec 接受了未定义的 score_action")
    except AssertionError:
        pass

    # 9. 「裁决未关闭」不等于「没有分」：pending_adjudication 按 §9.5 保留临时均值，
    #    它必须过 B-MS-001；真正要挡的是 not_observed 等三种状态被填上分，
    #    以及待裁决维度**丢了**临时分。
    def _mini(status: str, score: float | None) -> ValidityContext:
        ctx = ValidityContext(root=Path("."))
        ctx.results = {
            "records": [{
                "run_id": "R1",
                "scores": {"P1": {"total_weight": 1.0, "available_weight": 1.0,
                                  "score_0_100": 50.0,
                                  "dimensions": [{"dimension": "L1_CORRECTNESS",
                                                  "weight": 1.0, "score_status": status,
                                                  "final_score": score}]}},
            }],
        }
        return ctx

    def _ms001(status: str, score: float | None) -> str:
        for check in check_missing(_mini(status, score)):
            if check.check_id == "B-MS-001":
                return check.status
        return "MISSING"

    expect(_ms001("pending_adjudication", 1.5) == "VALID",
           "待裁决维度带 §9.5 临时分被误判为矛盾——这是把「裁决未关闭」读成了「无分」")
    expect(_ms001("pending_adjudication", None) == "INVALID",
           "待裁决维度丢了临时分却未报矛盾")
    for _status in ("not_observed", "not_applicable", "unscorable_missing_evidence"):
        expect(_ms001(_status, 0.0) == "INVALID",
               f"{_status} 被填上分却未报矛盾（方案 §14.1 明令禁止）")

    return problems


__all__ = [
    "SCHEMA_VERSION",
    "ADJUDICATION_FILE",
    "ValidityCheck",
    "FamilyVerdict",
    "ValidityReport",
    "ValidityContext",
    "load_context",
    "worst_validity",
    "check_input_binding",
    "check_judge_validity",
    "check_absolute_composition",
    "check_comparison",
    "check_missing",
    "check_hardgate",
    "check_traceability",
    "check_fairness",
    "evaluate_batch",
    "evaluate_release_gate",
    "write_report",
    "selftest",
]
