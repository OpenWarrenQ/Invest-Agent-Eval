# -*- coding: utf-8 -*-
"""Layer 2 的执行前过程合同（§12.1）：把**已经冻结**的那部分素材变成机器可读的合同。

Layer 2 的五个子项里，T（工具与参数有效性）、P（必要结果节点）、V（必要验证动作）、
R（可恢复异常）都需要一份运行前就冻结的合同才有权威的分子分母；效率那一项需要
预算与可比条件。``process_quality`` 因此长期只出效率分，其余四项 ``UNKNOWN``，
而报告只能说一句"过程合同未冻结"——**说不出缺的是哪一项、哪几道题、卡住哪个维度**。

本模块做两件事，都是为了把那句话变成可执行的清单：

1. **把冻结素材收拢成合同文件**（``03_compiled_assets/process_contract.json``）。
   素材全部来自已冻结、只读的资产：``Smoke12_12题评分资产_人阅版_v1.4.xlsx``
   ／``03_12题技术指标``（预期能力路径、参考工具（非强制）、四个预算、效率可比、
   Trace 要求）与各题卡第六节。**逐字保留原文**，不做解析性改写。
2. **把缺的项显式标成缺**。§12.1 列的九项里，只有工具等价策略、资源预算、
   效率可比条件、指定模式这四项在资产里有权威来源；关键参数约束、必要结果节点及
   完成证据、必要验证动作、可恢复异常类型、Planning 适用性**在资产里都没有**。
   本模块对它们一律写 ``null`` 并把 item 记进 ``missing``——**绝不从题面或能力路径
   推测一份填进去**：分子分母一旦来自推测，"每个平台都做对"和"每个平台都做错"
   会被算成同一个分数，而报告上看不出区别。

**为什么效率那一项要单独看**：十二道题的 ``效率可比`` 列全部写着
``unknown；三平台统一排除``。也就是说资产自己就声明了这批的共同结论——
**跨平台效率不可比**。合同把这个声明逐字记进 ``efficiency_comparability``，
并给出 ``cross_platform_comparable=False``，于是"效率分只作单次运行的诊断、
不得用于三平台排名"从注释变成可判定的字段。

**字段就绪审计**（``audit_fields``）来自 Layer 2 方案的第五节采集清单。它回答方案
第七节第 2 步那个问题——"三条真实 Trace 里 P0/P1 字段是否实际存在"——逐条 runlog
给出一份 present/missing 表，并指出缺哪个字段会挡住哪个维度。缺字段与"Agent 没做"
是两件事：审计只报采集事实，不报执行结论。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from eval_suite.core import layers as L
from eval_suite.layer2 import tool_matching as TM

SCHEMA_VERSION = "harness-process-contract/1.0.0"
FILE_NAME = "process_contract.json"

#: §12.1 要求的合同项。``frozen`` 表示**资产里有权威来源**，``None`` 表示没有。
#: 这里只登记"要求什么"，取值逻辑在 :func:`build_contract`。
ITEM_REGISTRY: dict[str, dict[str, str]] = {
    "allowed_tools": {
        "name_cn": "合法/等价/禁止工具",
        "requirement": "§12.1 要求在运行前冻结允许工具集合与等价路径；"
                       "并明令不得因工具名不同直接扣分",
    },
    "expected_mode": {
        "name_cn": "指定模式",
        "requirement": "Direct / Dynamic，取题集「模式／路由」列（题卡「任务设置」行兜底）",
    },
    "resource_budget": {
        "name_cn": "资源参考预算",
        "requirement": "时延 / 工具调用 / Token / 重试四项上限，用于 §12.4 的 B_k",
    },
    "efficiency_comparability": {
        "name_cn": "效率可比条件",
        "requirement": "§12.4 第二道门的前置：环境与计价口径是否支持跨平台比效率",
    },
    "required_tools": {
        "name_cn": "必要工具（P 的分母）",
        "requirement": (
            "§12.2 P 的权威分母：由题集 03 技术指标页参考工具列（三轮题集分别叫"
            "「参考工具（非强制）」「参考工具（非强制总规则）」「参考工具」）解析出的"
            "必要工具集合，含别名折叠与可选剔除；工具名先归一，避免三家叫法不同造成误判"
        ),
    },
    "key_parameter_constraints": {
        "name_cn": "关键参数约束",
        "requirement": "每次调用必须满足的参数规则（T 的分子分母来源）",
    },
    "required_result_nodes": {
        "name_cn": "必要结果节点及依赖",
        "requirement": "P 的分子分母来源；须带节点权重与依赖关系",
    },
    "completion_evidence": {
        "name_cn": "完成证据",
        "requirement": "每个必要结果节点的「算完成」判据；没有它 P 只能靠观感",
    },
    "required_verification_actions": {
        "name_cn": "必要验证动作",
        "requirement": "V 的分子分母来源",
    },
    "recoverable_error_types": {
        "name_cn": "可恢复异常类型",
        "requirement": "R 的分子分母来源；须区分「可恢复」与「应终止」",
    },
    "planning_applicability": {
        "name_cn": "Planning 适用性",
        "requirement": "§12.5：题面是否前置要求显式计划、计划时点；决定 Planning 是判分还是 N/A",
    },
}

#: 打分**必须**齐全的合同项。缺任何一项，对应维度就没有权威分子分母。
#:
#: **2026-10-26 口径**：本轮功能路径的 T 直接来自运行记录（成功率），P 的分母来自
#: 题集的必要工具列，因此 T/P 只依赖 ``required_tools`` 一项。§12 原公式里的参数约束、
#: 结果节点、完成证据随「测评优化事项汇总」第 1 条一并**暂缓**（见 :data:`DEFERRED_ITEMS`）；
#: 失败恢复的 V/R 自动公式同样本轮不启用，改由 Judge / 人工承担。
SCORING_CRITICAL_ITEMS: tuple[str, ...] = (
    "required_tools",
)

#: 本轮**暂缓**的合同项（登记且如实报告为缺，但**不挡**功能路径出分）。
#: 值写明暂缓原因，报告据此说明「为什么这一项还没冻结却不出分」。
DEFERRED_ITEMS: dict[str, str] = {
    "key_parameter_constraints": "本轮 T 取工具调用成功率，不做逐次参数合规判定（优化事项第 1 条）",
    "required_result_nodes": "本轮 P 取必要工具命中率，不按带权节点清单计分（优化事项第 1 条）",
    "completion_evidence": "节点级完成判据本轮不启用；改由 Judge 评链路质量",
    "required_verification_actions": "失败恢复本轮不由自动公式出分，改由 Judge / 人工判断",
    "recoverable_error_types": "可恢复异常分类本轮不启用自动指标（优化事项第 1 条）",
    "planning_applicability": "Planning 属条件诊断，本轮不进分",
}

#: 维度 → 该维度出分所需的合同项。报告据此回答「为什么这一维不出分」。
DIMENSION_ITEMS: dict[str, tuple[str, ...]] = {
    "L2_FUNCTIONAL_PATH": ("required_tools",),
    "L2_RECOVERY": (),          # 本轮由 Judge 承担，无自动公式分子分母
    "L2_PLANNING": (),          # 条件诊断，不进分
}

#: 合同项 → ``layers.EVIDENCE_GROUPS`` 里对应的证据组。补资产时要补什么，答案
#: 就在那组的 ``required_fields`` 里；**从 ``layers`` 现取而不是抄一份字段名**，
#: 否则证据组改了、合同还指着一份过期的清单，"缺哪一列"又会变成一句空话。
ITEM_EVIDENCE_GROUPS: dict[str, tuple[str, ...]] = {
    "required_tools": ("PATH-CONTRACT",),
    "key_parameter_constraints": ("PATH-TRACE",),
    "required_result_nodes": ("PATH-CONTRACT",),
    "completion_evidence": ("PATH-CONTRACT",),
    "required_verification_actions": ("REC-VERIFY",),
    "recoverable_error_types": ("REC-EVENT",),
    "planning_applicability": ("PATH-PLAN",),
}


def evidence_fields(item_id: str) -> list[str]:
    """该合同项对应的证据组要求采集的字段名（去重、保序）。

    §12.1 说"缺什么"、``layers.EVIDENCE_GROUPS`` 说"该采什么字段"，把两者接上，
    补资产的清单才是可执行的。
    """
    wanted = ITEM_EVIDENCE_GROUPS.get(item_id, ())
    out: list[str] = []
    for group in L.EVIDENCE_GROUPS:
        if group.evidence_group_id not in wanted:
            continue
        for field in group.required_fields:
            if field not in out:
                out.append(field)
    return out


# --------------------------------------------------------------------------
# Layer 2 方案第五节：采集字段清单与就绪审计
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class FieldRequirement:
    """一个应采集字段。``field`` 是 runlog 里的路径，``[]`` 表示"任一元素"。"""

    field: str
    priority: str          # P0 / P1 / P2（Layer 2 方案第五节）
    purpose: str
    blocks: tuple[str, ...] = ()   # 缺这个字段会挡住哪些 L2 维度/子项
    source: str = "跑批脚本 / Harness / Tool Adapter"


#: 方案第五节表格的逐行落地。**顺序即优先级顺序**，报告照这个顺序排。
FIELD_REQUIREMENTS: tuple[FieldRequirement, ...] = (
    FieldRequirement("run_id", "P0", "评测对齐", ()),
    FieldRequirement("task_id", "P0", "评测对齐", ()),
    FieldRequirement("harness", "P0", "评测对齐", ()),
    FieldRequirement("batch_as_of", "P0", "评测对齐（时点截断依据）", ()),
    FieldRequirement("telemetry.model", "P0", "评测对齐（控制条件）", ()),
    FieldRequirement("tool_calls[].name", "P0", "工具调用准确率", ("L2_FUNCTIONAL_PATH",)),
    FieldRequirement("tool_calls[].args", "P0", "工具调用准确率（关键参数）", ("L2_FUNCTIONAL_PATH",)),
    FieldRequirement("tool_calls[].status", "P0", "工具调用准确率 / 功能路径", ("L2_FUNCTIONAL_PATH",)),
    FieldRequirement("tool_calls[].result", "P0", "功能路径（节点完成证据）", ("L2_FUNCTIONAL_PATH",)),
    FieldRequirement("telemetry.started_at", "P0", "运行效率", ("L2_EFFICIENCY",)),
    FieldRequirement("telemetry.ended_at", "P0", "运行效率", ("L2_EFFICIENCY",)),
    FieldRequirement("metrics.latency_seconds", "P0", "运行效率", ("L2_EFFICIENCY",)),
    FieldRequirement("telemetry.input_tokens", "P0", "运行效率", ("L2_EFFICIENCY",)),
    FieldRequirement("telemetry.output_tokens", "P0", "运行效率", ("L2_EFFICIENCY",)),
    FieldRequirement("plan.has_plan", "P1", "规划能力（能否看到 Plan）", ("L2_PLANNING",)),
    FieldRequirement("plan.items", "P1", "规划能力（计划覆盖的必要子目标）", ("L2_PLANNING",)),
    FieldRequirement("steps", "P1", "功能路径（步骤事件与依赖）", ("L2_FUNCTIONAL_PATH",)),
    FieldRequirement("verification_events", "P1", "验证与恢复（验证动作）", ("L2_RECOVERY",)),
    FieldRequirement("errors", "P1", "验证与恢复（异常类型）", ("L2_RECOVERY",)),
    FieldRequirement("metrics.retries", "P1", "验证与恢复（重试与恢复）", ("L2_RECOVERY",)),
    FieldRequirement("agents.detected", "P2", "工具调用准确率 / 功能路径（子 Agent）",
                     ("L2_FUNCTIONAL_PATH",)),
    FieldRequirement("artifacts", "P2", "功能路径（产物关联证据）", ("L2_FUNCTIONAL_PATH",)),
)


def _present(value: Any) -> bool:
    """字段"有值"的判据：``None``/空串/空容器都算没有。

    "字段在、但值是空"与"字段不在"在这里**合并**处理，因为下游两个都用不了；
    要区分这两种情况得看 ``observed`` 原文，报告里也一并给出。
    """
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, dict, set)):
        return len(value) > 0
    return True


def _probe(run: Mapping[str, Any], path: str) -> Any:
    """按 ``a.b[].c`` 取值；``[]`` 表示"该列表里任一元素有值即可"。"""
    parts = path.split(".")

    def walk(node: Any, index: int) -> Any:
        if index == len(parts):
            return node
        if not isinstance(node, Mapping):
            return None
        key = parts[index]
        if key.endswith("[]"):
            seq = node.get(key[:-2])
            if not isinstance(seq, Sequence) or isinstance(seq, (str, bytes)):
                return None
            for item in seq:
                got = walk(item, index + 1)
                if _present(got):
                    return got          # 任一元素有值即算这个字段采到了
            return None
        if key not in node:
            return None
        return walk(node[key], index + 1)

    return walk(run, 0)


def audit_fields(run: Mapping[str, Any]) -> dict[str, Any]:
    """一条 runlog 的字段就绪表（Layer 2 方案第五节 / 第七节第 2 步）。

    只报**采集事实**：哪个字段有值、哪个没有、缺它会挡住哪个维度。不报执行结论——
    缺 ``steps`` 不等于 Agent 没走步骤，这两件事的差别正是方案反复强调的那一条。
    """
    rows: list[dict[str, Any]] = []
    for req in FIELD_REQUIREMENTS:
        value = _probe(run, req.field)
        rows.append({
            "field": req.field,
            "priority": req.priority,
            "purpose": req.purpose,
            "present": _present(value),
            "observed": "" if value is None else str(value)[:120],
            "blocks": list(req.blocks),
        })

    missing = [row for row in rows if not row["present"]]
    totals: dict[str, int] = {}
    present_counts: dict[str, int] = {}
    for row in rows:
        totals[row["priority"]] = totals.get(row["priority"], 0) + 1
        if row["present"]:
            present_counts[row["priority"]] = present_counts.get(row["priority"], 0) + 1

    blocked = sorted({dim for row in missing for dim in row["blocks"]})
    return {
        "fields": rows,
        "missing": [row["field"] for row in missing],
        "missing_by_priority": {
            priority: [row["field"] for row in missing if row["priority"] == priority]
            for priority in ("P0", "P1", "P2")
        },
        "coverage_by_priority": {
            priority: round(present_counts.get(priority, 0) / count, 4)
            for priority, count in sorted(totals.items())
        },
        "blocked_dimensions": blocked,
    }


# --------------------------------------------------------------------------
# 合同编译
# --------------------------------------------------------------------------

def _asset_source(question: Any, column: str) -> str:
    """拼一条「哪份题集／哪张表／哪一列」的出处串。

    出处写死成 ``Smoke12／…`` 的后果：ARCH 批次的过程合同里每一条冻结项都自称来
    自 Smoke12，事后按出处回查就会翻错文件。所以数据集取题集标签（``Smoke12``／
    ``ARCH 第一轮``／``ARCH 第二轮``），表名取本题 ``reference_tools_source``
    里那截真实表名——那一截本来就带着「实际命中的表 + 列」，不必再猜。
    """
    dataset = str(getattr(question, "original_suite", "") or "").strip()
    sheet = ""
    head = str(getattr(question, "reference_tools_source", "") or "").split("／", 1)[0]
    if head.startswith("03") or "技术指标" in head:
        sheet = head
    return "／".join(part for part in (dataset, sheet, column) if part)


def _efficiency_comparability(raw: str, source: str = "") -> dict[str, Any]:
    """解析``效率可比``列。只认两种明确的写法，其余一律``unknown``。

    实测十二道题全部是 ``unknown；三平台统一排除``，ARCH 两轮**没有这一列**。
    **不把 unknown 读成可比**：读反了的后果是报告给出一个资产明确排除的三平台
    效率排名。``source`` 由调用方按实际题集给，走不到那一列时说明「本批题集没有
    这一列」，而不是含糊地指向一个不存在的表。
    """
    text = (raw or "").strip()
    excluded = "排除" in text
    comparable = text.startswith("是") and not excluded
    return {
        "raw": text or "（资产未填）",
        "cross_platform_comparable": bool(comparable),
        "excluded": bool(excluded),
        "status": "comparable" if comparable else "excluded" if excluded else "unknown",
        "source": source or "题集 03 技术指标页／效率可比（本批题集无此列）",
    }


def _empty(item_id: str, reason: str) -> dict[str, Any]:
    return {"value": None, "frozen": False, "reason": reason,
            "requirement": ITEM_REGISTRY[item_id]["requirement"],
            "evidence_fields": evidence_fields(item_id)}


def build_contract(questions: Iterable[Any], *,
                   asset: str = "",
                   generated_at: str | None = None) -> dict[str, Any]:
    """把冻结资产编译成过程合同。``questions`` 为 :class:`testset.Question`。"""
    tasks: dict[str, Any] = {}
    for question in questions:
        tid = str(question.task_id)
        budget = {
            "latency_seconds": question.budget_latency_seconds,
            "tool_calls": question.budget_tool_calls,
            "billable_tokens": question.budget_billable_tokens,
            "retries": question.budget_retries,
        }
        has_budget = any(value is not None for value in budget.values())
        budget_source = (
            _asset_source(question, "时延·工具调用·Token·重试预算")
            if has_budget
            else "（本批题集未给预算列——效率维度随之为 UNKNOWN，不折 0）"
        )
        comparability = _efficiency_comparability(
            question.efficiency_comparable,
            _asset_source(question, "效率可比") if question.efficiency_comparable else "",
        )
        required_tools = TM.parse_required_tools(question.reference_tools)
        # 必有数据工具的出处逐字冻结：新版题集写在题卡「六｜技术执行要求／
        # 模式/能力路径/工具参考」，旧版单列成「03_12题技术指标／参考工具（非强制）」。
        # 不写清楚事后回答不了「P 的分母是按资产哪一格算的」。
        tools_source = str(getattr(question, "reference_tools_source", "") or "").strip() \
            or _asset_source(question, "参考工具")

        entry: dict[str, Any] = {
            # 冻结项：逐字原文 + 来源，便于回查是哪一列
            "capability_path": question.capability_path,
            "reference_tools": question.reference_tools,
            "reference_tools_source": tools_source,
            "trace_requirement": question.trace_requirement,
            "expected_mode": {**{"value": question.expected_mode, "frozen": bool(question.expected_mode)},
                              "source": str(getattr(question, "expected_mode_source", "") or "")
                                        or _asset_source(question, "模式／路由")},
            "allowed_tools": {
                "value": {
                    "policy": "capability_equivalent",
                    # 资产原文（题卡第六节）：不强制具体厂商工具名；允许等价工具；
                    # 不得因工具名不同直接扣分。技术指标页也说"具体工具名仅作历史
                    # 路径参考"。所以工具**名字**不参与判分。
                    "name_based_scoring": False,
                    "reference_tools_raw": question.reference_tools,
                },
                "frozen": True,
                "source": tools_source,
                "requirement": ITEM_REGISTRY["allowed_tools"]["requirement"],
            },
            "resource_budget": {
                "value": budget,
                "frozen": has_budget,
                "source": budget_source,
                "requirement": ITEM_REGISTRY["resource_budget"]["requirement"],
            },
            "efficiency_comparability": {
                "value": comparability,
                "frozen": True,
                "source": comparability["source"],
                "requirement": ITEM_REGISTRY["efficiency_comparability"]["requirement"],
            },
            # §12.2 P 的分母：题集「参考工具（非强制）」列归一后的必要工具集合。
            # 工具名先过 tool_matching 归一（剥 mcp__<server>__ 前缀），别名与
            # 「可选」按题集原文括注解析，避免三家叫法不同被误判成不同工具。
            # 单元格为空才算「没冻结」；写「无需工具」是**已冻结**（说明本题不用工具）。
            "required_tools": {
                "value": required_tools,
                "frozen": bool(str(question.reference_tools or "").strip()),
                "source": tools_source,
                "requirement": ITEM_REGISTRY["required_tools"]["requirement"],
                "evidence_fields": evidence_fields("required_tools"),
            },
            # 未冻结项：一律 null，理由写清楚缺什么、谁能补
            "key_parameter_constraints": _empty(
                "key_parameter_constraints",
                "资产只有能力路径描述与参考工具名，没有逐次调用的参数规则"
                "（如必填参数、取值域、口径约束）"),
            "required_result_nodes": _empty(
                "required_result_nodes",
                "资产给的是能力路径描述（如「行情生成器：证券、价格类型、时点、币种、市场阶段」），"
                "不是带权重与依赖的节点清单；拆分这份描述属于资产冻结决策，不由代码代做"),
            "completion_evidence": _empty(
                "completion_evidence",
                "没有节点级的「算完成」判据；缺它时 P 只能靠观感，而观感会与 Layer 1 的"
                "覆盖度重复计分（方案第三、四节都禁止）"),
            "required_verification_actions": _empty(
                "required_verification_actions",
                "资产未声明本题必须执行的验证动作；runlog 也没有 verification 事件"),
            "recoverable_error_types": _empty(
                "recoverable_error_types",
                "资产未区分「可恢复异常」与「应终止异常」；照实际发生的错误反推分母"
                "会把「没遇到异常」和「遇到了且修好」算成同一个分数"),
            "planning_applicability": _empty(
                "planning_applicability",
                "资产未声明题面是否前置要求显式计划，也没有计划时点字段"),
        }

        missing = [item for item in ITEM_REGISTRY
                   if not (entry.get(item) or {}).get("frozen")]
        critical_missing = [item for item in SCORING_CRITICAL_ITEMS if item in missing]
        entry["missing"] = missing
        # 暂缓项：仍如实登记为「缺」，但不挡功能路径出分。
        entry["deferred"] = [i for i in missing if i in DEFERRED_ITEMS]
        entry["scoring_ready"] = not critical_missing
        entry["scoring_blocked_by"] = critical_missing
        tasks[tid] = entry

    blocked_counts: dict[str, int] = {}
    for entry in tasks.values():
        for item in entry["scoring_blocked_by"]:
            blocked_counts[item] = blocked_counts.get(item, 0) + 1

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at or datetime.now().isoformat(timespec="seconds"),
        # ``asset`` 常常是 ``Path``（``config.TEST_SET_XLSX``）。落盘前一律转成
        # 字符串：``json.dumps`` 遇到 ``WindowsPath`` 会直接抛 TypeError，
        # 而这条路径只在 ``compile`` 时才走到——错在这里等于整批编译不出来。
        "asset": str(asset or ""),
        "item_registry": ITEM_REGISTRY,
        "scoring_critical_items": list(SCORING_CRITICAL_ITEMS),
        "field_requirements": [
            {"field": r.field, "priority": r.priority, "purpose": r.purpose,
             "blocks": list(r.blocks), "source": r.source}
            for r in FIELD_REQUIREMENTS
        ],
        "tasks": tasks,
        "summary": {
            "tasks": len(tasks),
            "scoring_ready": sum(1 for e in tasks.values() if e["scoring_ready"]),
            "blocked_by_item": dict(sorted(blocked_counts.items())),
            "deferred_items": dict(sorted(DEFERRED_ITEMS.items())),
            "required_tools_frozen": sum(
                1 for e in tasks.values() if (e.get("required_tools") or {}).get("frozen")
            ),
            "efficiency_excluded": sum(
                1 for e in tasks.values()
                if (e["efficiency_comparability"]["value"] or {}).get("excluded")
            ),
            "note": "scoring_ready=True 才允许 T/P/V/R 出分；缺项一律 UNKNOWN，不折 0",
        },
    }


def write_contract(payload: Mapping[str, Any], out_dir: str | Path) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / FILE_NAME
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def load_contract(path: str | Path) -> dict[str, Any]:
    """读合同；缺失或损坏返回空字典，调用方按"合同未冻结"处理。"""
    try:
        payload = json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def task_entry(contract: Mapping[str, Any] | None, task_id: str) -> dict[str, Any]:
    """取某题的合同条目；没有就返回 ``{}``（= 全缺，不是"全过"）。"""
    return dict(((contract or {}).get("tasks") or {}).get(str(task_id)) or {})


def blockers(entry: Mapping[str, Any]) -> list[str]:
    """该题还缺哪些合同项——报告里"为什么这一维不出分"的答案。"""
    return list(entry.get("scoring_blocked_by") or [])


def item_names(item_ids: Iterable[str]) -> list[str]:
    return [ITEM_REGISTRY[i]["name_cn"] for i in item_ids if i in ITEM_REGISTRY]


def console_lines(payload: Mapping[str, Any]) -> list[str]:
    summary = payload.get("summary") or {}
    lines = [
        f"过程合同：{summary.get('tasks', 0)} 道题，可评分子项齐全 "
        f"{summary.get('scoring_ready', 0)} 道；"
        f"效率可比被排除 {summary.get('efficiency_excluded', 0)} 道",
    ]
    blocked = summary.get("blocked_by_item") or {}
    if blocked:
        lines.append("  仍缺（挡住功能路径 T/P 出分）：")
        for item, count in blocked.items():
            lines.append(f"    {ITEM_REGISTRY.get(item, {}).get('name_cn', item):<16} {count} 道题")
    else:
        lines.append("  功能路径 T/P 的合同项（必要工具）已齐全")
    deferred = summary.get("deferred_items") or {}
    if deferred:
        lines.append("  本轮暂缓（不挡出分）：")
        for item, why in deferred.items():
            lines.append(f"    {ITEM_REGISTRY.get(item, {}).get('name_cn', item):<16} {why}")
    return lines


# --------------------------------------------------------------------------
# 自检
# --------------------------------------------------------------------------

def selftest() -> list[str]:
    """断言合同口径，不依赖任何批次产物。"""
    problems: list[str] = []

    for item in SCORING_CRITICAL_ITEMS:
        if item not in ITEM_REGISTRY:
            problems.append(f"关键合同项 {item} 不在登记表里")
    for item in DEFERRED_ITEMS:
        if item not in ITEM_REGISTRY:
            problems.append(f"暂缓项 {item} 不在登记表里")
        if item in SCORING_CRITICAL_ITEMS:
            problems.append(f"暂缓项 {item} 不应同时是关键项")
    for item, meta in ITEM_REGISTRY.items():
        if not meta.get("requirement") or not meta.get("name_cn"):
            problems.append(f"合同项 {item} 缺少中文名或要求说明")

    run = {
        "run_id": "X-1", "task_id": "T", "harness": "OpenClaw-Codex", "batch_as_of": "2026-01-01",
        "telemetry": {"model": "m", "started_at": "a", "ended_at": "b",
                      "input_tokens": 1, "output_tokens": 2},
        "metrics": {"latency_seconds": 1.0, "retries": 0},
        "tool_calls": [{"name": "t", "args": "{}", "status": "completed", "result": "ok"}],
        "plan": {"has_plan": False, "items": []},
        "errors": ["e"], "agents": {"detected": ["a"]}, "artifacts": [{"path": "p"}],
    }
    audit = audit_fields(run)
    if "steps" not in audit["missing"]:
        problems.append("缺 steps 字段应被审计标出来")
    if "verification_events" not in audit["missing"]:
        problems.append("缺 verification_events 字段应被审计标出来")
    if not audit["coverage_by_priority"].get("P0"):
        problems.append("P0 覆盖率不应为空")
    if set(audit["blocked_dimensions"]) & {"L2_FUNCTIONAL_PATH"} and \
            "tool_calls[].name" in audit["missing"]:
        problems.append("工具调用字段齐全时不应把功能路径判为受阻")

    # 空列表/空串要算"没采到"：把 [] 读成"采到了"会让缺字段看起来齐全。
    if _present([]) or _present("") or _present({}) or _present(None):
        problems.append("空值不得算作字段已采集")
    if not _present([{"name": "t"}]):
        problems.append("非空列表应算作已采集")

    # unknown 不得读成可比。
    if _efficiency_comparability("unknown；三平台统一排除")["cross_platform_comparable"]:
        problems.append("三平台统一排除不得读成跨平台可比")
    if _efficiency_comparability("")["status"] != "unknown":
        problems.append("空值应读成 unknown")
    if not _efficiency_comparability("是")["cross_platform_comparable"]:
        problems.append("明确写'是'才应读成可比")

    # 未冻结项不得被填上值。
    class _Q:
        task_id = "T"
        capability_path = "能力路径"
        reference_tools = "工具A"
        trace_requirement = "Trace要求"
        expected_mode = "Direct"
        efficiency_comparable = "unknown；三平台统一排除"
        budget_latency_seconds = 1.0
        budget_tool_calls = 2.0
        budget_billable_tokens = 3.0
        budget_retries = 4.0

    payload = build_contract([_Q()])
    entry = payload["tasks"]["T"]
    # 题集填了参考工具 → required_tools 已冻结 → 功能路径应判可评分。
    if not entry["scoring_ready"]:
        problems.append("题集给出参考工具时功能路径应判可评分")
    if entry["scoring_blocked_by"]:
        problems.append("可评分时不应有受阻项")
    if not entry["required_tools"]["frozen"]:
        problems.append("题集填了参考工具却没冻结 required_tools")
    if entry["required_tools"]["value"]["required"] != ["工具a"]:
        problems.append("参考工具未归一（预期 工具a）")
    # 暂缓项仍须如实记进 missing，但不得出现在受阻项里。
    for item in DEFERRED_ITEMS:
        if item not in entry["missing"]:
            problems.append(f"暂缓项 {item} 应记进 missing")
        if item in entry["scoring_blocked_by"]:
            problems.append(f"暂缓项 {item} 不应挡住功能路径出分")
    # 单元格为空 → 未冻结 → 不可评分。
    class _Q2(_Q):
        task_id = "T2"
        reference_tools = ""
    empty_entry = build_contract([_Q2()])["tasks"]["T2"]
    if empty_entry["scoring_ready"]:
        problems.append("参考工具为空时不得判为可评分")
    if "required_tools" not in empty_entry["scoring_blocked_by"]:
        problems.append("参考工具为空时应把 required_tools 记为受阻项")
    if not entry["allowed_tools"]["value"]["name_based_scoring"] is False:
        problems.append("工具名不得参与判分")
    if entry["resource_budget"]["value"]["latency_seconds"] != 1.0:
        problems.append("预算未从任务资产带入")
    return problems
