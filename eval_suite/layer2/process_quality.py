"""Layer 2 process-quality scoring: the three L2 dimensions and the Planning diagnostic.

Layer 2 scores **observable execution**, never the hidden reasoning behind it, and
never rewards a good answer by inference (see the three-layer evaluation plan,
§12).  The three top-level dimensions are fixed by ``layers.L2_METRICS``:

===========================  ==================================================
维度                          本模块对应物
===========================  ==================================================
§12.2 功能路径                 :func:`score_functional_path`
§12.3 失败恢复                 :func:`score_recovery`
§12.4 执行效率                 :func:`score_efficiency`
§12.5 Planning 条件诊断        :func:`planning_diagnostic`
§12.6 状态、合成               :func:`score_run`
===========================  ==================================================

**The formulas come from the plan, not from this module.**  §12.2 gives
``S_path = 5 × (0.4T + 0.6P)``, §12.3 gives ``S_recovery = 5 × (0.6V + 0.4R)``,
§12.4 gives ``E_k = min(1, B_k / X_k)`` and ``S_eff = 5 × (0.4E_latency +
0.3E_tokens + 0.3E_cost)``.  Their coefficients are recorded here as named
constants so a calibration round has exactly one place to edit, and so a reader
can check them against the plan without reverse-engineering an expression.

**2026-10-26 当轮口径（「测评优化事项汇总」第 1 条）**：

* §12.2 ``T`` = 工具调用**成功率**（不区分工具），``P`` = **必要工具命中率**
  （必要工具取自题集「参考工具（非强制）」列，见 :mod:`tool_matching`）。
* §12.4 效率子权重本轮取 **时延 0.5 / Token 0.5 / Cost 0.0**（Cost 不计入）。
* §12.3 失败恢复的 V/R **自动公式暂缓**，改由 Judge 承担（见
  :data:`RECOVERY_DEFERRED_TO_JUDGE`）。

**硬约束（与 ``layers.py`` 的四条同源，改代码前先读）**：

1. **子项缺数据 → ``UNKNOWN``，不是 0。** 没有任何一条分支会把"拿不到证据"
   折成低分。这正是 §12.2 的"不把 Trace 漏采当作节点未完成"和 §12.3 的
   "Trace 不能证明是否发生异常时为 HOLD/UNKNOWN，而不是零分"。
2. **子项不适用 → ``N/A``；降级计分只允许在方案明确许可处，且必须说出来。**
   §12.3 的"没有异常时 R 为 N/A，维度分仅按 V 形成"与 §12.4 的"若不同平台价格
   不可比，Cost 需单独报告或统一定价口径"是两处**方案自己给的**替代处置，可以
   据此降级；其他情况一律不得按剩余项重算后仍称完整分（§12.6）。降级必须落到
   ``status=PARTIAL``、``coverage`` 与 ``detail`` 三处，不能只体现在分里。
3. **关键证据不可观测 → 维度 ``HOLD``。** 不可观测与未执行是两回事，见
   ``score_functional_path`` 对 ``answer_only`` 的处置。
4. **不因调用少、轮次少、工具不同就加减分。** §12.2 边界原文："不因调用次数少
   自动给高分；不因未用『推荐工具』判错"。任务资产 ``must_not_require`` 里也
   明写"特定厂商工具名"不得作为要求，所以 T 只看**返回是否关联**这类可判事实。

**为什么本模块不读冻结引擎的 ``evaluate_functional_path`` / ``evaluate_failure_recovery``。**
那两个函数已冻结，但**没有实现 §12 的公式**：它们只在 runlog 带
``validator_observations``（适配器产出）时才做结构化计数，否则退回
"有事件就 pass 5.0 / 无错误就 pass 5.0"的兜底，且 ``effect_type`` 是 ``cap``
——只给 Judge 分设上限，并不独立定分。本项目 36 个 runlog **全部没有**
``validator_observations``，所以那条路径实际不可达，兜底才是常态。本模块按 §12
出分、按 §12.1 的过程合同判可判性；两者口径不同，不要互相引用。
**过程合同从注释变成入参**（``03_compiled_assets/process_contract.json``，由
:mod:`eval_suite.layer2.process_contract` 编译）。此前 T/P/V/R 的可判性是本模块里的一个
布尔常量，报告因此只能说一句「过程合同未冻结」，说不出缺哪一项、卡住哪个子项。
现在合同按题传入：未就绪时把**缺的是哪一项**回填到子项与维度的 ``detail``，
就绪时才走各函数末尾的 ``NotImplementedError`` 接入点。效率那一路还读合同里的
``efficiency_comparability``——资产声明跨平台不可比时（本批十二题即如此），
效率维度被标成 ``cross_platform_comparable=False``。**出得了分不等于能排名**，
这在 §12.4 里本来就是两道不同的门。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Iterable, Mapping

from eval_suite.core import config as C
from eval_suite.core import layers as L
from eval_suite.layer2 import process_contract as PC
from eval_suite.layer2 import tool_matching as TM

# --------------------------------------------------------------------------
# Formula coefficients (§12.2 / §12.3 / §12.4)
# --------------------------------------------------------------------------
#
# 系数的**唯一权威在 ``config``**（``LAYER2_*_SUBWEIGHTS``），那里同时带着
# 「建议初稿、未经会议确认」的来源标注。这里只做转存与别名，改数请改配置。

#: §12.2 ``S_path = 5 × (0.4T + 0.6P)``。P 权重更大：更有证据的是"结果节点是否
#: 真的完成"，而不是"调用看起来是否合规"。
PATH_TOOL_WEIGHT = C.LAYER2_PATH_SUBWEIGHTS["T"]
PATH_NODE_WEIGHT = C.LAYER2_PATH_SUBWEIGHTS["P"]

#: §12.3 ``S_recovery = 5 × (0.6V + 0.4R)``。
RECOVERY_VERIFY_WEIGHT = C.LAYER2_RECOVERY_SUBWEIGHTS["V"]
RECOVERY_RESTORE_WEIGHT = C.LAYER2_RECOVERY_SUBWEIGHTS["R"]

#: §12.4 ``S_eff = 5 × (0.4E_latency + 0.3E_tokens + 0.3E_cost)``。
EFF_LATENCY_WEIGHT = C.LAYER2_EFFICIENCY_SUBWEIGHTS["latency"]
EFF_TOKENS_WEIGHT = C.LAYER2_EFFICIENCY_SUBWEIGHTS["tokens"]
EFF_COST_WEIGHT = C.LAYER2_EFFICIENCY_SUBWEIGHTS["cost"]

#: 维度分满值。九维一律 0—5（§12.6"再形成 0—5 维度分"）。
MAX_SCORE = 5.0

#: 「可评分覆盖率」的分母口径：只数**适用**的子项，不适用（N/A）的不进分母。
#: 这是 §12.6 末尾"缺失范围、Trace 覆盖率"两个报告项的来源。
SUBITEM_UNKNOWN = "UNKNOWN"
SUBITEM_NA = "N/A"

#: 合成状态（``layers.SCORE_STATUS`` 的子集 + 过程质量特有的诊断出口）。
PROCESS_STATUS = ("SCORED", "PARTIAL", "HOLD", "UNKNOWN", "N/A")

#: 权重来源声明。**必须随每次输出一起走**：这些系数是建议初稿而非会议定稿
#: （原文见 ``config.LAYER2_WEIGHTS_PROVENANCE``），只报分不带出处会让人误当定论。
WEIGHTS_PROVENANCE = C.LAYER2_WEIGHTS_PROVENANCE


#: §12.4 的**第二道门**在这里明说而不在这里判：效率分只在"结果质量处于可比区间"
#: 时才有意义，而结果质量属 Layer 1，本模块看不到。不声明的后果是具体的——
#: 20261014-100211 批次里 Codex 效率分最高（均值 4.65，因为它几乎不调工具、
#: 耗时 29.5s），但成功率只有 0.1667；把效率分读成总排名会正好把最差的判成最好。
QUALITY_FLOOR_NOT_EVALUATED = (
    "§12.4 第二道门（结果质量处于可比区间）未在本模块评估：结果质量属 Layer 1。"
    "效率分单独不可用于排名——低耗可能来自少做事而非做得省。"
    "引用本分项时必须与 Layer 1 结果并列呈现。"
)

#: §12.4 的**环境可比**这一侧单独声明一次。资产「效率可比」列写的是
#: ``unknown；三平台统一排除``——方案允许"仅披露"，但**不允许**把被排除的口径
#: 拿去排名。它与 :data:`QUALITY_FLOOR_NOT_EVALUATED` 是两道不同的门，所以要两句。
EFFICIENCY_NOT_CROSS_PLATFORM_COMPARABLE = (
    "资产声明本批跨平台效率不可比（效率可比列 = unknown；三平台统一排除）："
    "效率分只作单次运行的预算诊断，不得据此对平台排名（§12.4 第二道门）。"
)

#: 子项 → 缺哪些 §12.1 合同项时该子项没有权威分子分母。
#: 用于把「过程合同未冻结」拆成可执行的补采集清单。
#:
#: **2026-10-26 口径**：T 直接取自运行记录的成功率，不依赖任何合同项；P 依赖
#: ``required_tools``（题集必要工具）。V/R 的自动公式本轮暂缓（见
#: :data:`RECOVERY_DEFERRED_TO_JUDGE`），因此不再登记阻断项。
CONTRACT_ITEM_BLOCKERS: dict[str, tuple[str, ...]] = {
    "T": (),
    "P": ("required_tools",),
    "V": (),
    "R": (),
    "planning": (),
}

#: 失败恢复本轮改由 Judge / 人工承担（「测评优化事项汇总」第 1 条）：
#: 先解决失败归因（必要重试 / 无效尝试 / 环境超时 / Agent 自身），再谈自动指标。
#: 有整题重发记录时仍按重发的当场事实出分（那是最硬的恢复证据）。
RECOVERY_DEFERRED_TO_JUDGE = (
    "本轮失败恢复不由自动公式出分（优化事项第 1 条）：先解决失败归因，V/R 自动指标暂缓，"
    "改由 Judge 评链路质量；有整题重发记录时仍按重发事实出分。"
)


def _verdict(status: str, score: float | None, detail: str) -> dict[str, Any]:
    """子项结论。``score is None`` 当且仅当状态不是数值分（UNKNOWN/N/A/HOLD）。"""
    return {"status": status, "score": score, "detail": detail}


def _ratio_verdict(passed: float | None, checked: float | None,
                   *, unit: str, na_if_zero: bool = False,
                   na_reason: str = "") -> dict[str, Any]:
    """按 ``passed / checked`` 出分。**分母不可用时不返回 0**。

    三条互不相同的出口，混起来就是方案反复警告的那种 bug：

    * ``checked is None`` / ``>0`` 但 ``passed is None`` → ``UNKNOWN``（拿不到数）
    * ``checked == 0`` 且 ``na_if_zero`` → ``N/A``（这类动作本题就没有）
    * ``checked == 0`` 但不允许 N/A → ``UNKNOWN``（该有却一个都没记，是漏采）
    """
    if checked is None or checked < 0 or passed is None:
        return _verdict(SUBITEM_UNKNOWN, None, f"{unit}：计数缺失，无法判定")
    if checked == 0:
        if na_if_zero:
            return _verdict(SUBITEM_NA, None, na_reason or f"{unit}：本题不需要")
        # 分母为零而合同又要求它存在，说明采集漏了而不是"没有"。
        return _verdict(SUBITEM_UNKNOWN, None, f"{unit}：合同要求但计数为 0，疑漏采")
    ratio = min(1.0, max(0.0, passed / checked))
    return _verdict("PASS", MAX_SCORE * ratio, f"{unit}：{passed:g}/{checked:g} = {ratio:.4f}")


# --------------------------------------------------------------------------
# §12.1 执行前过程合同
# --------------------------------------------------------------------------

#: 兼容常量：**未传过程合同**时 T/P/V/R 一律 ``UNKNOWN``。
#:
#: §12.1 要求在运行前为每题冻结一份合同（合法/等价/禁止工具、关键参数约束、
#: 必要结果节点及依赖、完成证据、必要验证动作、可恢复异常类型、资源预算、
#: 效率可比条件、Planning 适用性）。现在这份合同由
#: :mod:`eval_suite.layer2.process_contract` 从已冻结资产编译成
#: ``03_compiled_assets/process_contract.json``，并按题传入本模块。
#:
#: 本常量只服务于**没有合同入参**的旧调用（例如直接用本模块做探针）。判某个批次
#: 就绪与否请用 :func:`contract_state`——把「这一批缺哪几项」重新压回一个布尔值，
#: 报告就只能回到「过程合同未冻结」那一句。合同缺位的后果仍然是：分子分母都没有
#: 权威定义，唯一可能的替代分母是同批实际发生的调用，那会把「每个平台都做对」和
#: 「每个平台都做错」判成同一个分数。
PROCESS_CONTRACT_AVAILABLE = False


def contract_state(process_contract: Mapping[str, Any] | None,
                   task_id: Any) -> tuple[bool, list[str]]:
    """(本题 §12.1 合同是否就绪, 仍缺的关键项)。

    合同缺失 → ``(False, [])``：**不是**「全过」，而是「没有权威来源」。就绪时
    才允许 T/P/V/R 出分；缺项时把缺的是哪几项原样带出去，报告据此回答
    「为什么这一维不出分」。
    """
    entry = PC.task_entry(process_contract, str(task_id or ""))
    if not entry:
        return False, []
    return bool(entry.get("scoring_ready")), list(entry.get("scoring_blocked_by") or [])


def _contract_blocked_note(subitem: str, blockers: list[str],
                           entry: Mapping[str, Any]) -> str:
    """子项级的「缺哪一项」：合同文件整体不在时给的是另一句话。"""
    if not entry:
        return "过程合同未编译（03_compiled_assets/process_contract.json 缺失），无权威分子分母"
    missing = [i for i in CONTRACT_ITEM_BLOCKERS.get(subitem, ()) if i in blockers]
    if missing:
        return "过程合同仍缺：" + "、".join(PC.item_names(missing))
    frozen = PC.item_names(CONTRACT_ITEM_BLOCKERS.get(subitem, ()))
    if not frozen:
        return "过程合同该子项未登记"
    # 本子项的合同项齐了、是**同维其他子项**缺项把维度拖住：说清楚是哪一种，
    # 否则报告会把「已冻结」读成「还缺」。
    return ("本子项合同项已冻结（" + "、".join(frozen) + "），"
            "但同维其他子项缺项，维度整体不出分")


def _dimension_blockers(subitems: Iterable[str], blockers: list[str]) -> list[str]:
    """本维**自己**缺的合同项：别的维度缺项不该写进本维的说明里。"""
    relevant = [i for s in subitems for i in CONTRACT_ITEM_BLOCKERS.get(s, ())]
    return [i for i in relevant if i in blockers]


def _contract_blocked_detail(label: str, subitems: Iterable[str], blockers: list[str],
                             entry: Mapping[str, Any]) -> str:
    if not entry:
        return f"过程合同未编译，{label} 无权威分子分母（不折 0）"
    mine = _dimension_blockers(subitems, blockers)
    if not mine:
        return f"过程合同未冻结，{label} 无权威分子分母（不折 0）"
    return (f"过程合同仍缺 {'、'.join(PC.item_names(mine))}："
            f"{label} 无权威分子分母，记 UNKNOWN 不折 0（§12.1）")


def _calls_note(calls: Mapping[str, Any]) -> str:
    """工具调用量是怎么数出来的，附在功能路径的说明里。

    「父会话 3 次」与「父会话 1 次 + 子 Agent 2 次」都要能读出来：只报一个合计数，
    读者拿原始 trace 对不上；只报父会话，子 Agent 干的活就看不见了。
    """
    sub = int(calls.get("subagent_count") or 0)
    parent = int(calls.get("parent_count") or 0)
    if sub:
        return f"；调用量＝父会话 {parent} 次 + 子 Agent {sub} 次"
    if not calls.get("included_subagents", True):
        return f"；调用量＝父会话 {parent} 次（子 Agent 未计入，按配置关闭）"
    if calls.get("subagents_captured"):
        return f"；调用量＝父会话 {parent} 次（子会话明细已采集，其中 0 次调用）"
    return f"；调用量＝父会话 {parent} 次（未采集到子会话明细）"


def score_functional_path(run: Mapping[str, Any], *,
                          contract: Mapping[str, Any] | None = None,
                          process_contract: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """§12.2 功能路径。``S_path = 5 × (0.4T + 0.6P)``。

    **2026-10-26 口径**（「测评优化事项汇总」第 1 条）：

    * ``T`` = 工具调用**成功率** = 1 − 失败调用数 / 总调用数。**管它调的是什么工具**，
      成功就行——所以 T 只来自运行记录，不依赖任何合同项。
    * ``P`` = 必要工具**命中率** = 已调用的必要工具数 / 合同冻结的必要工具数。
      必要工具来自题集的「必有数据工具」（题卡「六｜技术执行要求／模式/能力路径/
      工具参考」那一格，或旧版的「03_12题技术指标／参考工具（非强制）」一列），
      先经 :mod:`tool_matching` 归一（剥 ``mcp__<server>__`` 前缀、
      折叠「历史别名」、剔除「可选」），再按归一后的名字比对——**各平台工具名
      不一致也能对上**。

    **T 与 P 都把子 Agent 里发生的工具调用算进来**（``[layer2]
    count_subagent_tool_calls``）。子 Agent 只是本题的一种执行手段，它调了必含
    工具就是调了；实测 90 条记录里有 36 条的必含工具**只在子 Agent 里**出现过，
    只统计父会话会得出与原始 trace 明显矛盾的 T/P。

    两条硬约束仍然生效：Trace 不可观测 → 维度 ``HOLD``；分子分母测不到 →
    ``UNKNOWN``/``N/A``，**不折 0**。P 的合同项（``required_tools``）没冻结时，
    P 记 ``UNKNOWN`` 并在 detail 里点名缺的是哪一项。
    """
    visibility = str(run.get("trace_visibility") or "")
    modes = ("answer_only", "partial", "black_box")
    trace_gap = visibility.startswith(modes)

    if trace_gap:
        # 不可观测 ≠ 没执行。§12.2 边界："不把 Trace 漏采当作节点未完成"。
        # 这一支**不能**退化成 UNKNOWN 后直接进 PARTIAL：答案级 Trace 下连
        # 事件序列都读不到，任何节点结论都是编的，所以维度整体 HOLD。
        return _dimension(
            "L2_FUNCTIONAL_PATH", "HOLD", None,
            subitems={
                "T": _verdict(SUBITEM_UNKNOWN, None, f"trace_visibility={visibility}，调用不可见"),
                "P": _verdict(SUBITEM_UNKNOWN, None, f"trace_visibility={visibility}，节点不可见"),
            },
            detail=f"Trace 可见性 {visibility}：不可判定为未完成",
        )

    entry = PC.task_entry(process_contract, str(run.get("task_id") or ""))
    blockers = list(entry.get("scoring_blocked_by") or [])
    required_tools = dict(entry.get("required_tools") or {})
    value = dict(required_tools.get("value") or {})
    required = list(value.get("required") or [])
    aliases = dict(value.get("aliases") or {})
    needs_tools = bool(value.get("needs_tools"))
    frozen = bool(required_tools.get("frozen"))

    # 父会话 + 子 Agent 的全部调用。两段分开留着，报告里要能回答「这 5 次里几次
    # 出在子 Agent」——只报一个合计数，读者对不上原始 trace。
    calls = TM.run_tool_calls(run)
    stats = TM.tool_stats(calls["calls"])
    calls_note = _calls_note(calls)
    subitems: dict[str, dict[str, Any]] = {}
    parts: list[tuple[str, float, float]] = []      # (子项, 权重, 取值 0..1)

    # ---- T：工具调用成功率（全量调用，不分工具） ----
    if stats["total"] == 0:
        if needs_tools:
            capture = ("" if calls["subagents_captured"]
                       else "；且该平台没有子会话明细，不能排除调用发生在未采集的子会话里")
            subitems["T"] = _verdict(
                SUBITEM_UNKNOWN, None,
                f"合同要求工具，但记录里 0 次调用（疑漏采，不折 0）{capture}",
            )
        else:
            subitems["T"] = _verdict(
                SUBITEM_NA, None, "本题不要求工具，且记录里没有工具调用")
    else:
        t = float(stats["success_rate"])
        subitems["T"] = _verdict(
            "PASS", t,
            f"工具调用成功率 {stats['ok']:g}/{stats['total']:g}"
            f"（失败 {stats['failed']:g} 次，含 error 与非成功状态）{calls_note}",
        )
        parts.append(("T", PATH_TOOL_WEIGHT, t))

    # ---- P：必要工具命中率（对比合同冻结的必要工具集合） ----
    if not frozen:
        subitems["P"] = _verdict(
            SUBITEM_UNKNOWN, None,
            _contract_blocked_note("P", blockers, entry),
        )
    elif not needs_tools:
        subitems["P"] = _verdict(
            SUBITEM_NA, None, "题集「参考工具」= 无需工具，本题不要求调用工具")
    else:
        hit, miss = TM.matched_required_tools(required, stats["names"], aliases)
        p_value = (len(hit) / len(required)) if required else 0.0
        subitems["P"] = _verdict(
            "PASS" if p_value >= 1.0 else "FAIL", p_value,
            f"必要工具命中 {len(hit)}/{len(required)}（父会话与子 Agent 合并计）"
            + (f"；未命中：{'、'.join(miss)}" if miss else "（全部命中）"),
        )
        parts.append(("P", PATH_NODE_WEIGHT, p_value))

    extras: dict[str, Any] = {
        "required_tools": required if frozen else None,
        "required_tools_optional": list(value.get("optional") or []) if frozen else None,
        "tool_stats": {k: stats[k] for k in ("total", "failed", "ok", "success_rate")},
        # 调用量的父子拆分：T/P 的分子分母都按「父 + 子」算，报告要能逐格对账。
        "tool_call_sources": {
            "parent": calls["parent_count"],
            "subagent": calls["subagent_count"],
            "subagents_included": calls["included_subagents"],
            "subagents_captured": calls["subagents_captured"],
        },
        "invoked_tools": stats["names"],
    }

    unknown = [k for k, v in subitems.items() if v["status"] == SUBITEM_UNKNOWN]
    if unknown:
        return _dimension(
            "L2_FUNCTIONAL_PATH", "UNKNOWN", None, subitems,
            detail="关键计数缺失，功能路径不出分：" +
                   "；".join(subitems[k]["detail"] for k in unknown),
            **extras,
        )

    if not parts:
        return _dimension(
            "L2_FUNCTIONAL_PATH", "N/A", None, subitems,
            detail="本题不要求调用工具，且未发生工具调用：功能路径不适用（§12.2）",
            **extras,
        )

    got_weight = sum(w for _, w, _ in parts)
    raw = sum(w * v for _, w, v in parts)
    score = round(MAX_SCORE * raw / got_weight, 4)
    symbols = {"T": "T", "P": "P"}
    labels = {"T": "工具调用成功率", "P": "必要工具命中率"}
    divisor = "" if abs(got_weight - 1.0) < 1e-9 else f" ÷ {got_weight:.2f}"
    formula = {
        "expression": "5 × (" + " + ".join(f"{w:.2f}·{symbols[k]}" for k, w, _ in parts)
                      + ")" + divisor,
        "substitution": "5 × (" + " + ".join(f"{w:.2f}×{v:.4f}" for _, w, v in parts)
                        + ")" + divisor,
        "score": score,
        "weight_sum": got_weight,
        "terms": [{"key": k, "label": labels[k], "weight": w, "value": v}
                  for k, w, v in parts],
        "note": "" if not divisor else f"按可算子项权重 {got_weight:.2f} 归一",
    }
    status = "SCORED" if abs(got_weight - 1.0) < 1e-9 else "PARTIAL"
    detail = (
        f"T={subitems['T']['score']:.4f}（工具成功率）、"
        f"P={subitems['P']['score']:.4f}（必要工具命中率）"
        if "P" in subitems and subitems["P"]["score"] is not None
        else "仅 T 可算（P 不适用），按 T 权重归一"
    )
    # 调用量的父子拆解进「说明」这一列：17 表只印子项分，不印子项 detail，
    # 不留这一句，读者对不上「T 的成功率是按几次算的、为什么比 trace 里多」。
    detail = detail + calls_note
    return _dimension(
        "L2_FUNCTIONAL_PATH", status, score, subitems,
        detail=detail, coverage=got_weight, formula=formula, **extras,
    )


def _rerun_credit(rerun: Mapping[str, Any]) -> tuple[float, str]:
    """补跑档位 → ``R`` 信用（0..1）。档位表在 ``config.RERUN_RECOVERY_CREDIT``。

    为什么不是「恢复=1／没恢复=0」：补跑救回来只证明链路**能**恢复，不证明它恢复得
    便宜。给满分等于告诉读者「多烧一个作答窗口不要紧」，而「运行效率」那一维正好在
    量同一件事的反面。
    """
    table = C.RERUN_RECOVERY_CREDIT
    if not rerun.get("recovered"):
        return float(table.get("unrecovered", 0.0)), "补跑后仍不可用"
    count = max(1, int(rerun.get("rerun_count") or 1))
    key = f"attempt_{min(count, 3)}"
    return float(table.get(key, table.get("attempt_3", 0.0))), f"第 {count} 次补跑后可用"


def _recovery_from_rerun(rerun: Mapping[str, Any]) -> dict[str, Any]:
    """整题重发给出的恢复结论（``PARTIAL``：只有 R 有证据，V 记 N/A）。

    为什么这条分支排在过程合同之前：补跑记录是**跑批当场**写下的事实（哪一格没交出
    可评分的东西、重发了几次、最后补回来没有），它不依赖 §12.1 的 T/P/V/R 合同，
    也不依赖 trace 可见性。合同没冻结的批次照样知道自己重跑过几次——把它压成
    UNKNOWN，等于用「资产没编好」掩盖「这一格确实重发过」。
    """
    credit, note = _rerun_credit(rerun)
    score = round(MAX_SCORE * credit, 4)
    extra = float(rerun.get("extra_seconds") or 0.0)
    first = str(rerun.get("first_reason") or rerun.get("first_health") or "")
    peers = "、".join(rerun.get("group_with") or [])
    detail = (
        f"{note}；首次不合格：{first[:80]}；整题重发 {len(rerun.get('group_with') or [])} 家"
        f"（{peers}），额外 {extra:g} 秒；R 信用 {credit:.2f}"
        f"（档位表未审批，见 config.RERUN_RECOVERY_CREDIT）"
    )
    formula = {
        "expression": (f"5 × ({RECOVERY_VERIFY_WEIGHT:.2f}·V + "
                       f"{RECOVERY_RESTORE_WEIGHT:.2f}·R) ÷ {RECOVERY_RESTORE_WEIGHT:.2f}"
                       "（V=N/A）"),
        "substitution": (f"5 × ({RECOVERY_RESTORE_WEIGHT:.2f}×{credit:.4f})"
                         f" ÷ {RECOVERY_RESTORE_WEIGHT:.2f}"),
        "score": score,
        "weight_sum": RECOVERY_RESTORE_WEIGHT,
        "terms": [{"key": "R", "label": "R", "weight": RECOVERY_RESTORE_WEIGHT,
                   "value": credit}],
        "note": (f"V 记 N/A（整题重发不产生验证动作证据），按剩余权重 "
                 f"{RECOVERY_RESTORE_WEIGHT:.2f} 归一；R 信用 {credit:.2f}"),
    }
    return _dimension(
        "L2_RECOVERY", "PARTIAL", score,
        subitems={
            "V": _verdict(SUBITEM_NA, None, "整题重发不产生「验证动作」证据，V 记 N/A"),
            "R": _verdict("PASS" if rerun.get("recovered") else "FAIL", credit, note),
        },
        detail=detail, coverage=RECOVERY_RESTORE_WEIGHT,
        rerun=dict(rerun),
        credit_approved=C.RERUN_RECOVERY_CREDIT_APPROVED,
        formula=formula,
    )


def score_recovery(run: Mapping[str, Any], *,
                   contract: Mapping[str, Any] | None = None,
                   process_contract: Mapping[str, Any] | None = None,
                   rerun: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """§12.3 失败恢复。有异常时 ``S = 5 × (0.6V + 0.4R)``；无异常时仅按 V。

    ``V`` = 已完成必要验证动作权重 / 必要验证动作权重
    ``R`` = 成功恢复异常权重 / 已发生可恢复异常权重

    §12.3 的三条边界都要落地：无异常时 ``R`` 记 ``N/A``（**不是** 100%，也不是 0）；
    无必要验证动作且无异常时维度 ``N/A``；Trace 不足以证明是否发生异常时
    ``HOLD/UNKNOWN``。

    **本轮自动公式暂缓**：按「测评优化事项汇总」第 1 条，失败恢复先解决失败归因，
    V/R 自动指标暂不启用，改由 Judge 评链路质量；Trace 可见时维度记 ``N/A``
    （见 :data:`RECOVERY_DEFERRED_TO_JUDGE`），最终分落到 Judge 代理。

    ``rerun`` 是本批的整题重发记录（``batch_report.json`` 的 ``rerun.cells``）。
    有它就优先用它出分：重发是**已发生、且已定论**的异常，恢复结果（补回来没有、
    补了几次）比 trace 里有没有记「验证动作」更直接地回答「这条链路恢复得了吗」。
    """
    if isinstance(rerun, Mapping) and rerun and not rerun.get("triggered", True):
        # 这一格**本来跑好了**，只是同题另一家坏了、整组重发时陪着又发了一趟
        # （见 ``pipeline.repair_gaps`` 的 ``triggered``）。它没失败过，恢复信用
        # 不该记在它头上 —— 记 N/A（与无异常时同一口径），重发事实留在 ``rerun``。
        return _dimension(
            "L2_RECOVERY", SUBITEM_NA, None,
            subitems={
                "V": _verdict(SUBITEM_NA, None, "本轮不启用「必要验证动作」自动公式，V 记 N/A"),
                "R": _verdict(SUBITEM_NA, None, "本平台未失败，整题重发系受同题其他平台牵连，不计重跑扣分"),
            },
            detail=("本平台这一格未失败；整题重发 "
                    f"{len(rerun.get('group_with') or [])} 家是跟着同题的缺口走的，"
                    "不计重跑扣分"),
            rerun=dict(rerun),
            deferred_to_judge=True,
        )

    if isinstance(rerun, Mapping) and rerun and rerun.get("triggered", True):
        if rerun.get("penalty_exempt"):
            # 外部原因（网关余额不足 / 上游 token 失效）造成的重发：这一格压根没走到
            # 模型，与平台作答能力无关 —— 恢复信用**不扣**。仍然记下「补跑过」这件事，
            # 只是分不因此下降（V/R 记 N/A，最终分落到 Judge 代理，与无异常时同一口径）。
            return _dimension(
                "L2_RECOVERY", SUBITEM_NA, None,
                subitems={
                    "V": _verdict(SUBITEM_NA, None,
                                  "外部原因重发不产生验证动作证据，V 记 N/A"),
                    "R": _verdict(SUBITEM_NA, None,
                                  str(rerun.get("penalty_exempt_reason")
                                      or "外部原因导致的重发，不计恢复信用")),
                },
                detail=(str(rerun.get("penalty_exempt_reason")
                            or "外部原因（网关/上游不可用）导致的重发，不计重跑扣分")
                        + f"；整题重发 {len(rerun.get('group_with') or [])} 家"),
                rerun=dict(rerun),
                deferred_to_judge=True,
            )
        return _recovery_from_rerun(rerun)

    visibility = str(run.get("trace_visibility") or "")
    trace_ok = visibility in {"full", "complete"}

    if not trace_ok:
        # §12.3 原文："Trace 不能证明是否发生异常时为 HOLD/UNKNOWN，而不是零分"。
        return _dimension(
            "L2_RECOVERY", "HOLD", None,
            subitems={
                "V": _verdict(SUBITEM_UNKNOWN, None, f"trace_visibility={visibility}，验证动作不可见"),
                "R": _verdict(SUBITEM_UNKNOWN, None, "异常是否发生无法证明"),
            },
            detail=f"Trace 可见性 {visibility}：不能证明是否发生异常",
        )

    # 本轮 V/R 自动公式**暂缓**（优化事项第 1 条）：先解决失败归因，再谈自动指标。
    # 维度记 N/A —— 它不是「缺证据」（HOLD）也不是「没做」（0），而是**本轮不由自动
    # 公式判**。最终分由 Judge 共识承担（scoring 会把无过程分的情形记为 judge_proxy）。
    return _dimension(
        "L2_RECOVERY", SUBITEM_NA, None,
        subitems={
            "V": _verdict(SUBITEM_NA, None, "本轮不启用「必要验证动作」自动公式，V 记 N/A"),
            "R": _verdict(SUBITEM_NA, None, "本轮不启用「异常恢复」自动公式，R 记 N/A"),
        },
        detail=RECOVERY_DEFERRED_TO_JUDGE,
        deferred_to_judge=True,
    )


def score_efficiency(run: Mapping[str, Any], budget: Mapping[str, Any] | None, *,
                     cost_comparable: bool = False,
                     cross_platform_comparable: bool | None = None,
                     rerun: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """§12.4 执行效率。``E_k = min(1, B_k / X_k)``，``S = 5 × (0.4E_lat + 0.3E_tok + 0.3E_cost)``。

    这一维的**预算确实冻结在案**（``efficiency_budgets/<tid>.json``，来源
    ``frozen-core12-calibrated``），所以它是三个维度里唯一现在就出得了分的。
    两道门（环境可比、结果质量达最低区间）中，本函数只负责环境那一侧：
    ``cross_platform_comparable=False``（资产「效率可比」列排除）时，维度照常
    给出**单次运行的**预算占用分，但寄存器 ``cross_platform_comparable=False``
    并在 ``detail`` 里明写不可跨平台排名。``None`` 表示合同没说——记 ``None``，
    **不默认 True**：把未知读成可比，报告就会给出一个资产明确排除的排名。
    结果质量门属于上游，不在过程质量里判。
    """
    metrics = run.get("metrics") or {}
    budget = _unwrap_budget(budget)
    if not budget:
        return _dimension(
            "L2_EFFICIENCY", "UNKNOWN", None,
            subitems={"latency": _verdict(SUBITEM_UNKNOWN, None, "无预算")},
            detail="本题无冻结效率预算",
            cross_platform_comparable=cross_platform_comparable,
        )

    #: ``X_k`` 的取数口径与 ``contract.efficiency_metric_basis`` 对齐：
    #: latency=wall_clock_seconds、tokens=uncached_input_plus_output_when_available、
    #: tool_calls=all_attempted_tool_calls、retries=actual_retry_attempts。
    #: 注意 ``billable_tokens`` **不**等于 ``total_tokens``（后者含 cached_read），
    #: 用错了会在有缓存的平台上凭空放大利用率。
    actuals = {
        "latency": metrics.get("latency_seconds"),
        "tokens": metrics.get("billable_tokens"),
    }

    # 整题重发多烧的那一份并进分母。效率量的是「拿到这个答案一共花了多少」，
    # 不是「最后一次尝试花了多少」——只算最后一段，等于让重跑过的格子白占便宜，
    # 而它恰恰是最贵的那些。
    retry_seconds = 0.0
    retry_tokens = 0.0
    retry_note = ""
    # 同题跑好的平台被整组重发牵连着多跑了一趟，那不是它的账（见 pipeline.repair_gaps
    # 的 ``triggered``）。只有触发方把补跑多烧的墙钟/token 并进分母。
    #
    # ``penalty_exempt`` 的格子（外部原因：网关余额 / 上游 token 失效；或**点名重发**：
    # 判据/口径修正后由人指定的重跑）同样不并入：那一次重发的触发方**不是平台自己**
    # ——它这一格压根没走到模型，或者本来答得好好的、是我们改了判据要它重答一遍。
    # 账要和「失败恢复」维度一个口径（那边这类格子记 N/A、不计重跑扣分），否则同一件
    # 事在两处各算一遍：恢复信用不扣，效率却把这次重跑的墙钟与 token 记在它头上。
    if (isinstance(rerun, Mapping) and rerun and rerun.get("triggered", True)
            and not rerun.get("penalty_exempt")):
        retry_seconds = float(rerun.get("extra_seconds") or 0.0)
        retry_tokens = float(rerun.get("extra_billable_tokens") or 0.0)
        if retry_seconds and actuals["latency"] is not None:
            actuals["latency"] = float(actuals["latency"]) + retry_seconds
        elif retry_seconds:
            retry_note = f"补跑额外 {retry_seconds:g} 秒未计入（本题耗时缺失）"
        if retry_tokens and actuals["tokens"] is not None:
            actuals["tokens"] = float(actuals["tokens"]) + retry_tokens
        if retry_seconds or retry_tokens:
            retry_note = (retry_note or "含补跑") + (
                f"；已并入补跑：{retry_seconds:g} 秒 / {retry_tokens:g} token")

    subitems: dict[str, dict[str, Any]] = {}
    parts: list[tuple[str, float, float]] = []   # (子项, 权重, E_k) 仅收已算出的项
    unavailable: list[str] = []

    for key, weight, budget_key in (
        ("latency", EFF_LATENCY_WEIGHT, "latency_seconds"),
        ("tokens", EFF_TOKENS_WEIGHT, "billable_tokens"),
    ):
        limit = budget.get(budget_key)
        actual = actuals[key]
        if limit is None or actual is None:
            subitems[key] = _verdict(
                SUBITEM_UNKNOWN, None,
                f"缺{'预算' if limit is None else '实测'}（{budget_key}）",
            )
            unavailable.append(key)
            continue
        e = _efficiency_ratio(actual, limit)
        subitems[key] = _verdict("PASS", e, f"E={e:.4f}（B/X = {limit:g}/{actual:g}）")
        parts.append((key, weight, e))

    # Cost 单独处置：三平台若计价口径不可比，§12.4 允许"仅披露或改用统一影子价格"，
    # 而**不是**把缺的那 30% 权重重归一给别人——那会虚构一个本不可比的分数。
    # 因此 cost 不可比时，S_eff 按方案**在这两种情形下的取值**退化为
    # ``S = 5 × (E_lat + E_tok) / 2``（即归一化到剩余两项），并把覆盖权重记下来；
    # 这不是自创口径，而是 §12.4 原文允许的替代处置，且必须带 PARTIAL 标签。
    # 2026-10-26：本轮 cost 权重为 0（优化事项第 1 条）→ **不进分母**、不参与归一，
    # 也不因此标 PARTIAL。权重仍从 config 读，改回去只需改配置一处。
    cost_in_scope = EFF_COST_WEIGHT > 0
    if not cost_in_scope:
        subitems["cost"] = _verdict(
            SUBITEM_NA, None,
            "本轮 Cost 权重为 0，不计入效率分（优化事项第 1 条：时延 / Token 5:5）")
    elif cost_comparable:
        limit = budget.get("cost_cny")
        actual = metrics.get("cost_cny")
        if limit is None or actual is None:
            subitems["cost"] = _verdict(SUBITEM_UNKNOWN, None, "缺成本预算或实测")
            unavailable.append("cost")
        else:
            e = _efficiency_ratio(actual, limit)
            subitems["cost"] = _verdict("PASS", e, f"E={e:.4f}")
            parts.append(("cost", EFF_COST_WEIGHT, e))
    else:
        subitems["cost"] = _verdict(
            SUBITEM_NA, None, "Cost 计价口径不可比，仅披露不计入（§12.4）")

    if not parts:
        return _dimension("L2_EFFICIENCY", "UNKNOWN", None, subitems,
                          detail="关键计量全缺，不擅自补零（§12.4）",
                          cross_platform_comparable=cross_platform_comparable)

    got_weight = sum(w for _, w, _ in parts)
    raw = sum(w * e for _, w, e in parts)
    score = round(MAX_SCORE * raw / got_weight, 4)
    # 公式与代入值在**算分处**一起生成：报告层若自己再拼一遍，迟早会和这段
    # 算术不一致（改了权重却忘了改文案，读者看到的是一个对不上的式子）。
    symbols = {"latency": "E_lat", "tokens": "E_tok", "cost": "E_cost"}
    divisor = "" if abs(got_weight - 1.0) < 1e-9 else f" ÷ {got_weight:.2f}"
    expression = ("5 × (" + " + ".join(f"{w:.2f}·{symbols[k]}" for k, w, _ in parts)
                  + ")" + divisor)
    substitution = ("5 × (" + " + ".join(f"{w:.2f}×{e:.4f}" for _, w, e in parts)
                    + ")" + divisor)
    normalisation = ("" if not divisor else
                     f"按可算子项权重 {got_weight:.2f} 归一")
    formula = {
        "expression": expression,
        "substitution": substitution,
        "score": score,
        "weight_sum": got_weight,
        "terms": [{"key": k, "label": symbols[k], "weight": w, "value": e}
                  for k, w, e in parts],
        "note": normalisation,
    }

    cost_note = ""
    if not cost_in_scope:
        cost_note = "；本轮 Cost 权重为 0，不计入（优化事项第 1 条）"
    elif not cost_comparable:
        cost_note = "；Cost 计价口径不可比，仅按 §12.4 披露、不计入"
    if retry_note:
        cost_note = f"{cost_note}；{retry_note}" if cost_note else f"；{retry_note}"
    #: Cost 被排除时**不能**算完整分：分母已经从 1.0 缩到 0.7，分值尺度变了。
    #: 只算不说是 §12.6 明令禁止的"悄悄重归一后仍称完整分"。
    complete = (not unavailable) and (cost_comparable or not cost_in_scope)
    status = "SCORED" if complete else "PARTIAL"
    detail = (
        f"按已可算项加权（覆盖权重 {got_weight:.2f}，分母相应缩小），{cost_note.lstrip('；')}"
        if not complete else f"三项齐全{cost_note}"
    )
    if unavailable:
        detail += f"；缺 {sorted(unavailable)}"
    if cross_platform_comparable is False:
        detail += "；" + EFFICIENCY_NOT_CROSS_PLATFORM_COMPARABLE
    if not cost_in_scope:
        formula["note"] = "；".join(filter(None, [formula["note"],
                                                  "本轮 Cost 权重为 0，未计入"]))
    elif not cost_comparable:
        formula["note"] = "；".join(filter(None, [formula["note"],
                                                  "Cost 计价口径不可比，未计入"]))
    extras: dict[str, Any] = {"cross_platform_comparable": cross_platform_comparable,
                              "formula": formula}
    if isinstance(rerun, Mapping) and rerun:
        extras["rerun"] = dict(retry_seconds=retry_seconds, retry_tokens=retry_tokens,
                               rerun_count=rerun.get("rerun_count"),
                               recovered=rerun.get("recovered"),
                               extra_seconds_basis=rerun.get("extra_seconds_basis"))
    return _dimension("L2_EFFICIENCY", status, score, subitems, detail=detail,
                      coverage=got_weight, **extras)


def _unwrap_budget(budget: Mapping[str, Any] | None) -> dict[str, Any]:
    """剥掉 ``efficiency_budgets/<tid>.json`` 的信封，取出裸预算。

    ``compile_rubrics.make_budget`` 落盘的形状是
    ``{"formula_id", "source", "source_ref", "budget": {...}, "complexity_index",
    "factors"}``——**不是**裸的 ``{latency_seconds: ...}``。调用方直接传文件内容
    就会把 ``latency_seconds`` 读成 ``None``，于是三个子项全判"缺预算"、维度出
    UNKNOWN 而**看起来像数据缺失**。这里统一剥一层；已经是裸预算的照常返回。
    """
    if not budget:
        return {}
    inner = budget.get("budget")
    if isinstance(inner, Mapping):
        return dict(inner)
    return dict(budget)


def _efficiency_ratio(actual: float, limit: float) -> float:
    """``E_k = min(1, B_k / X_k)``（§12.4）。``X_k = 0`` 视为用满（E=1，不奖励为空）。"""
    if actual <= 0:
        return 1.0 if limit > 0 else 0.0
    return min(1.0, float(limit) / float(actual))


def planning_diagnostic(run: Mapping[str, Any], task: Mapping[str, Any] | None = None,
                        *, process_contract: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """§12.5 Planning 条件诊断。**不是维度**，不进九维任何分。

    §12.5 给了四个必须**同时**满足的条件：「复杂 Dynamic 任务、题目前置要求显式计划、
    所有候选均可公平采集、合同定义必要子目标和计划时点」。任一不满足就不输出诊断，
    而不是输出一个残缺的诊断让人误读。四条逐一落在这里，不合并成一句"条件不足"——
    报告使用者需要知道**是哪一条**不成立，才知道要不要补采集或改题。
    """
    task = task or {}
    reasons: list[str] = []

    mode = str(task.get("expected_mode") or "")
    if mode.lower() != "dynamic":
        reasons.append(f"非复杂 Dynamic 任务（expected_mode={mode or '未知'}）")

    # "题目前置要求显式计划"是题面属性。资产里没有任何字段声明它，所以取不到
    # 就当**不成立**：宁可不出诊断，也不能把"题面没要求"当成"要求了但没看到"。
    if not task.get("requires_explicit_plan"):
        reasons.append("任务资产未声明要求显式计划")

    # "所有候选均可公平采集"落在单条 runlog 上，就是这条 Trace 能不能看到 Plan。
    visibility = str(run.get("trace_visibility") or "")
    if not visibility.startswith(("full", "complete", "partial")):
        reasons.append(f"本条 Trace 不可采集计划（trace_visibility={visibility or '未知'}）")

    entry = PC.task_entry(process_contract, str(run.get("task_id") or ""))
    if not (entry.get("planning_applicability") or {}).get("frozen"):
        reasons.append("过程合同未冻结「Planning 适用性」（必要子目标与计划时点）")

    if reasons:
        return {"status": SUBITEM_NA, "detail": "§12.5 四条件不全，不输出诊断：" + "；".join(reasons),
                "reasons": reasons}
    raise NotImplementedError("过程合同冻结后接入计划覆盖率/依赖合理性等四项")


# --------------------------------------------------------------------------
# §12.6 状态、合成和输出
# --------------------------------------------------------------------------

#: 维度 → 该维度缺关键证据时能否降级出分。``L2_EFFICIENCY`` 可以，依据是 §12.4
#: 自己写的「若不同平台价格不可比，Cost 需单独报告或统一定价口径」——那是方案给的
#: **替代处置**，不是本模块的发明；降级时限用 PARTIAL + coverage 标注。
#: 另两维（§12.2/§12.3）的分子分母都还没定义，任何降级都是在编数，因此不允许。
DEGRADABLE_METRICS = frozenset({"L2_EFFICIENCY"})


def _dimension(metric_id: str, status: str, score: float | None,
               subitems: Mapping[str, Mapping[str, Any]],
               *, detail: str = "", coverage: float | None = None,
               **extras: Any) -> dict[str, Any]:
    """维度结论。``extras`` 用于维度特有的寄存器（如效率可比性），**不参与**分值
    计算，只是把「这个分能怎么用」和分放在一起，免得报告再猜一次。
    """
    dimension = {
        "metric_id": metric_id,
        "metric_cn": L.DIMENSION_CN.get(metric_id, metric_id),
        "status": status,
        "score_0_5": score,
        "detail": detail,
        "coverage": coverage,
        "subitems": dict(subitems),
    }
    dimension.update(extras)
    return dimension


@dataclass
class ProcessQuality:
    """一次运行的过程质量结论。与 Layer 1 并列呈现，**不用于补偿答案质量**（§12.6）。"""

    run_id: str
    task_id: str
    harness: str = ""
    dimensions: list[dict[str, Any]] = field(default_factory=list)
    planning: dict[str, Any] = field(default_factory=dict)
    overall_score_0_100: float | None = None
    score_status: str = "UNKNOWN"
    coverage: float = 0.0
    notes: list[str] = field(default_factory=list)
    #: §12.1 过程合同：本题 T/P/V/R 是否就绪、仍缺哪几项。报告据此说明
    #: 「为什么这一维不出分」，而不是回到「过程合同未冻结」一句。
    process_contract_ready: bool = False
    process_contract_blockers: list[str] = field(default_factory=list)
    #: §12.4 环境可比门：``True`` / ``False`` / ``None``（合同未声明）。**不默认 True**。
    efficiency_cross_platform_comparable: bool | None = None

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


def score_run(run: Mapping[str, Any], *, contract: Mapping[str, Any] | None = None,
              budget: Mapping[str, Any] | None = None,
              task: Mapping[str, Any] | None = None,
              cost_comparable: bool = False,
              process_contract: Mapping[str, Any] | None = None,
              rerun: Mapping[str, Any] | None = None) -> ProcessQuality:
    """合成一次运行的 Layer 2 结论（§12.6）。

    §12.6 的末句是这一段的全部理由：「Layer 2 总分只有在三个适用维度全部 READY、
    权重已冻结且效率可比时才生成；否则并列展示分项与可评分覆盖率」。因此本函数
    **不会**用可算的那一维除以三得出一个"总分"——那正是它禁止的事。

    ``process_contract`` 是本题的 §12.1 合同条目（``process_contract.json``）。
    它就绪与否决定 T/P/V/R 能不能出分，其 ``efficiency_comparability`` 决定效率分
    能不能跨平台比——两件事都写进返回体，报告不必再去别处找。
    """
    entry = PC.task_entry(process_contract, str(run.get("task_id") or ""))
    ready, blockers = contract_state(process_contract, run.get("task_id"))
    declared = (entry.get("efficiency_comparability") or {}).get("value") or {}
    comparable = declared.get("cross_platform_comparable")
    comparable = bool(comparable) if comparable is not None else None

    dims = [
        score_functional_path(run, contract=contract, process_contract=process_contract),
        score_recovery(run, contract=contract, process_contract=process_contract,
                       rerun=rerun),
        score_efficiency(run, budget, cost_comparable=cost_comparable,
                         cross_platform_comparable=comparable, rerun=rerun),
    ]
    planning = planning_diagnostic(run, task, process_contract=process_contract)

    scorable = [d for d in dims if d["status"] in ("SCORED", "PARTIAL")]
    notes: list[str] = []

    # §12.4 第二道门不在本模块，但必须在输出里留下痕迹：效率分不能单独排名。
    if any(d["metric_id"] == "L2_EFFICIENCY" and d["score_0_5"] is not None for d in dims):
        notes.append(QUALITY_FLOOR_NOT_EVALUATED)

    # 环境可比门单独再说一句：资产若已声明跨平台不可比，效率分连"诊断"都只能
    # 单次运行地看，不能被累加成平台之间的对比。
    if comparable is False:
        notes.append(EFFICIENCY_NOT_CROSS_PLATFORM_COMPARABLE)

    # 合同缺项清单跟着每次输出走：补一列资产就可能少一项，报告不该硬编码它。
    if blockers:
        notes.append("§12.1 过程合同仍缺 " + "、".join(PC.item_names(blockers))
                     + "：T/P/V/R 记 UNKNOWN 不折 0")

    # 降级维度不得被当成等价于完整维度：L2_EFFICIENCY 在 Cost 不可比时本来就只
    # 覆盖 0.7 权重，它"有分"不等于"够条件生成总分"。
    full = [d for d in dims if d["status"] == "SCORED"]
    if not scorable:
        notes.append("三个 L2 维度均无可采信分项，不生成总分（§12.6）")
    elif len(full) < len(dims):
        missing = [d["metric_id"] for d in dims if d["status"] != "SCORED"]
        degraded = [d["metric_id"] for d in scorable if d["status"] == "PARTIAL"]
        notes.append(
            f"仅 {len(full)}/{len(dims)} 维完整可评分，按 §12.6 并列展示分项，不生成总分；"
            f"缺 {missing}" + (f"；其中降级计分：{degraded}" if degraded else "")
        )

    return ProcessQuality(
        run_id=str(run.get("run_id") or ""),
        task_id=str(run.get("task_id") or ""),
        harness=str(run.get("harness") or ""),
        dimensions=dims,
        planning=planning,
        overall_score_0_100=None,     # §12.6：条件不齐时**有意**留空
        score_status="PARTIAL" if scorable and len(full) < len(dims)
                     else ("SCORED" if scorable else "UNKNOWN"),
        coverage=round(len(full) / len(dims), 4),
        notes=notes,
        process_contract_ready=ready,
        process_contract_blockers=blockers,
        efficiency_cross_platform_comparable=comparable,
    )


def score_runs(runs: Iterable[Mapping[str, Any]], *, contract: Mapping[str, Any] | None = None,
               budgets: Mapping[str, Mapping[str, Any]] | None = None,
               tasks: Mapping[str, Mapping[str, Any]] | None = None,
               cost_comparable: bool = False,
               process_contract: Mapping[str, Any] | None = None,
               reruns: Mapping[tuple[str, str], Mapping[str, Any]] | None = None
               ) -> list[ProcessQuality]:
    """按题把 §12.1 合同与重跑记录透传给 :func:`score_run`。

    ``reruns`` 键是 ``(平台, 任务ID)``：同一道题三个平台的重跑情况各不相同
    （整题重发时也可能只有一家补回来），按题号索引会把它们混成一条。
    """
    budgets = budgets or {}
    tasks = tasks or {}
    reruns = reruns or {}
    return [
        score_run(
            run,
            contract=contract,
            budget=budgets.get(str(run.get("task_id"))),
            task=tasks.get(str(run.get("task_id"))),
            cost_comparable=cost_comparable,
            process_contract=process_contract,
            rerun=reruns.get((str(run.get("harness") or ""), str(run.get("task_id") or ""))),
        )
        for run in runs
    ]


def selftest() -> list[str]:
    """返回问题清单；空列表即通过。与 ``layers.selftest`` 同款，供 CLI 调用。"""
    problems: list[str] = []

    # L2 必须正好三维，且三个维度的公式系数必须与方案 §12 一致。
    if len(L.L2_METRICS) != 3:
        problems.append(f"Layer 2 应为 3 维，实际 {len(L.L2_METRICS)}")
    if abs((PATH_TOOL_WEIGHT + PATH_NODE_WEIGHT) - 1.0) > 1e-9:
        problems.append("§12.2 子权重之和应为 1")
    if abs((RECOVERY_VERIFY_WEIGHT + RECOVERY_RESTORE_WEIGHT) - 1.0) > 1e-9:
        problems.append("§12.3 子权重之和应为 1")
    if abs((EFF_LATENCY_WEIGHT + EFF_TOKENS_WEIGHT + EFF_COST_WEIGHT) - 1.0) > 1e-9:
        problems.append("§12.4 子权重之和应为 1")

    # E_k = min(1, B/X)：超出预算不得给负分或超过 1，低于预算不得奖励超过 1。
    if _efficiency_ratio(120.0, 60.0) != 0.5:
        problems.append("E_k 未按 B/X 计算")
    if _efficiency_ratio(30.0, 60.0) != 1.0:
        problems.append("E_k 上界未截到 1（低于预算不得奖励超分）")
    if _efficiency_ratio(0.0, 60.0) != 1.0:
        problems.append("X_k=0 应用满预算，不得给 0 或 inf")

    # 硬约束 1/2：缺数据不得折成 0，不适用不得折成 0。
    if _ratio_verdict(None, 5, unit="t")["score"] is not None:
        problems.append("分子缺失应判 UNKNOWN 而非 0")
    if _ratio_verdict(0, 0, unit="t", na_if_zero=True)["status"] != SUBITEM_NA:
        problems.append("分母为零且允许 N/A 时应判 N/A")
    if _ratio_verdict(0, 0, unit="t")["status"] != SUBITEM_UNKNOWN:
        problems.append("分母为零且不允许 N/A 时应判 UNKNOWN 而非 0")

    # 可观测性门：answer_only 下功能路径必须 HOLD，不得退化成 UNKNOWN 或 0。
    path = score_functional_path({"trace_visibility": "answer_only"})
    if path["status"] != "HOLD":
        problems.append("answer_only 下功能路径应为 HOLD（不可观测≠未执行）")
    if path["score_0_5"] is not None:
        problems.append("HOLD 维度不得带分数")

    rec = score_recovery({"trace_visibility": "answer_only"})
    if rec["status"] != "HOLD":
        problems.append("Trace 不足时失败恢复应为 HOLD 而非 0")

    # 功能路径 T/P：T=工具成功率、P=必要工具命中率，S=5×(0.4T+0.6P)。
    fp_contract = {"tasks": {"T": {
        "scoring_ready": True, "scoring_blocked_by": [],
        "required_tools": {"value": {"required": ["finquery", "announcementdata"],
                                     "optional": [], "aliases": {}, "needs_tools": True},
                           "frozen": True},
    }}}
    fp = score_functional_path(
        {"run_id": "R", "task_id": "T", "trace_visibility": "full",
         "tool_calls": [
             {"name": "mcp__gildata__FinQuery", "status": "completed"},
             {"name": "AnnouncementData", "status": "completed"},
             {"name": "News", "status": "failed", "error": "boom"},
         ]},
        process_contract=fp_contract,
    )
    # T = 2/3，P = 2/2 → 5×(0.4×(2/3) + 0.6×1.0) = 4.3333
    if fp["status"] != "SCORED":
        problems.append("T/P 齐全时功能路径应为 SCORED")
    if abs(fp["score_0_5"] - 4.3333) > 1e-3:
        problems.append(f"功能路径 5×(0.4T+0.6P) 应为 4.3333，实际 {fp['score_0_5']}")
    if abs(fp["subitems"]["T"]["score"] - 2 / 3) > 1e-9:
        problems.append("T 未按 1−失败数/总数 计算")
    if abs(fp["subitems"]["P"]["score"] - 1.0) > 1e-9:
        problems.append("P 未按跨平台归一后的必要工具命中率计算")

    # 无需工具的题：T/P 均 N/A → 维度 N/A，不得折 0。
    fp_na = score_functional_path(
        {"run_id": "R", "task_id": "T", "trace_visibility": "full", "tool_calls": []},
        process_contract={"tasks": {"T": {
            "scoring_ready": True, "scoring_blocked_by": [],
            "required_tools": {"value": {"required": [], "optional": [], "aliases": {},
                                          "needs_tools": False}, "frozen": True}}}},
    )
    if fp_na["status"] != SUBITEM_NA or fp_na["score_0_5"] is not None:
        problems.append("无需工具且无调用时功能路径应为 N/A 且不带分")

    # 要求工具却 0 次调用 → T 记 UNKNOWN，不得折 0。
    fp_gap = score_functional_path(
        {"run_id": "R", "task_id": "T", "trace_visibility": "full", "tool_calls": []},
        process_contract=fp_contract,
    )
    if fp_gap["status"] != "UNKNOWN":
        problems.append("要求工具却 0 调用时应判 UNKNOWN 而非 0")

    # 子 Agent 里发生的调用同样计入 T/P（用户口径）：必含工具只出现在子会话里时，
    # 不能判成「没调用」。
    fp_sub = score_functional_path(
        {"run_id": "R", "task_id": "T", "trace_visibility": "full", "tool_calls": [],
         "agents": {"items": [
             {"tool_calls": [{"name": "FinQuery", "status": "completed"},
                             {"name": "AnnouncementData", "status": "completed"}]},
         ]}},
        process_contract=fp_contract,
    )
    if fp_sub["status"] != "SCORED" or abs(fp_sub["score_0_5"] - 5.0) > 1e-9:
        problems.append("必含工具只在子 Agent 里调用时，功能路径不得判 UNKNOWN/0")
    if fp_sub["tool_call_sources"]["subagent"] != 2:
        problems.append("子 Agent 调用数未记进 tool_call_sources")
    if "子 Agent 2 次" not in fp_sub["detail"]:
        problems.append("说明里必须写清调用量的父子拆分，人能对回原始 trace")
    # 父会话的失败调用与子会话的成功调用合并算成功率：1 失败 / 3 次。
    fp_mixed = score_functional_path(
        {"run_id": "R", "task_id": "T", "trace_visibility": "full",
         "tool_calls": [{"name": "News", "status": "failed", "error": "boom"}],
         "agents": {"items": [
             {"tool_calls": [{"name": "FinQuery", "status": "completed"}]},
             {"tool_calls": [{"name": "AnnouncementData", "status": "completed"}]},
         ]}},
        process_contract=fp_contract,
    )
    if abs(fp_mixed["subitems"]["T"]["score"] - 2 / 3) > 1e-9:
        problems.append("T 未把父子会话的调用合起来算成功率")
    if abs(fp_mixed["score_0_5"] - 4.3333) > 1e-3:
        problems.append(f"父子合并后功能路径应为 4.3333，实际 {fp_mixed['score_0_5']}")

    # 效率维：本轮 cost 权重为 0（优化事项第 1 条）→ 只按 时延/Token 5:5，且是完整分。
    eff = score_efficiency(
        {"metrics": {"latency_seconds": 60.0, "billable_tokens": 1000.0}},
        {"latency_seconds": 60.0, "billable_tokens": 2000.0},
    )
    if EFF_COST_WEIGHT != 0.0:
        problems.append("本轮 Cost 权重应为 0（优化事项第 1 条）")
    if eff["status"] != "SCORED":
        problems.append("Cost 权重为 0 时效率应为完整分 SCORED，不得标 PARTIAL")
    if eff["score_0_5"] != 5.0:
        problems.append(f"E_lat=1.0、E_tok=1.0 时应为 5.0，实际 {eff['score_0_5']}")
    if abs((eff["coverage"] or 0) - 1.0) > 1e-9:
        problems.append(f"Cost 不计时应覆盖全部权重 1.0，实际 {eff['coverage']}")
    if "Cost" not in eff["detail"]:
        problems.append("Cost 不计时必须在 detail 里披露，不能只体现在分里")

    # 时延 / Token 5:5（本轮口径）。
    eff3 = score_efficiency(
        {"metrics": {"latency_seconds": 60.0, "billable_tokens": 1000.0, "cost_cny": 1.0}},
        {"latency_seconds": 120.0, "billable_tokens": 1000.0, "cost_cny": 2.0},
        cost_comparable=True,
    )
    if eff3["status"] != "SCORED":
        problems.append("两项齐全时效率应为 SCORED")
    # E_lat=2→1.0 截顶、E_tok=1.0 → S=5×(0.5+0.5)=5.0
    if eff3["score_0_5"] != 5.0:
        problems.append(f"两项满预算 S_eff 应为 5.0，实际 {eff3['score_0_5']}")
    # 反向核一次：E_lat=1.0、E_tok=0.5 → S = 5×(0.5×1.0 + 0.5×0.5) = 3.75
    eff_mix = score_efficiency(
        {"metrics": {"latency_seconds": 60.0, "billable_tokens": 2000.0, "cost_cny": 2.0}},
        {"latency_seconds": 60.0, "billable_tokens": 1000.0, "cost_cny": 1.0},
        cost_comparable=True,
    )
    if abs(eff_mix["score_0_5"] - 3.75) > 1e-9:
        problems.append(f"时延/Token 5:5 加权应得 3.75，实际 {eff_mix['score_0_5']}")

    # 预算信封：调用方惯常直接传 efficiency_budgets/*.json 的全文，
    # 若不剥一层会把"有预算"读成"缺预算"，且症状是 UNKNOWN 而非报错。
    env = score_efficiency(
        {"metrics": {"latency_seconds": 60.0, "billable_tokens": 1000.0}},
        {"formula_id": "frozen-core12-calibrated", "source": "frozen",
         "budget": {"latency_seconds": 60.0, "billable_tokens": 2000.0}},
    )
    if env["status"] != "SCORED" or env["score_0_5"] != 5.0:
        problems.append("带信封的预算未被正确剥取（efficiency_budgets/*.json 形状）")

    # §12.6：不得用可算维度除以三造出总分。
    q = score_run({"run_id": "R", "task_id": "T", "trace_visibility": "answer_only",
                   "metrics": {}})
    if q.overall_score_0_100 is not None:
        problems.append("条件不齐时不得生成 Layer 2 总分（§12.6）")
    if not q.notes:
        problems.append("不生成总分时必须写明原因")

    # 效率分出分时必须带 §12.4 第二道门的未评估声明，否则分会被当排名用。
    q_eff = score_run(
        {"run_id": "R", "task_id": "T", "trace_visibility": "answer_only",
         "metrics": {"latency_seconds": 60.0, "billable_tokens": 1000.0}},
        budget={"latency_seconds": 60.0, "billable_tokens": 1000.0},
    )
    if not any("第二道门" in n for n in q_eff.notes):
        problems.append("效率分出分时必须声明 §12.4 第二道门未评估")

    # §12.1 合同：缺项要**点名**，就绪才放行，UNKNOWN 不得折 0。
    fake_contract = {
        "tasks": {"T": {
            "scoring_ready": False,
            "scoring_blocked_by": ["required_tools"],
            "required_tools": {"value": None, "frozen": False},
            "efficiency_comparability": {
                "value": {"cross_platform_comparable": False, "excluded": True}},
        }},
    }
    if contract_state(None, "T") != (False, []):
        problems.append("没有合同时应为「未就绪且无缺项清单」，不得当成全过")
    blocked_path = score_functional_path(
        {"run_id": "R", "task_id": "T", "trace_visibility": "full"},
        process_contract=fake_contract,
    )
    if blocked_path["status"] != "UNKNOWN" or blocked_path["score_0_5"] is not None:
        problems.append("必要工具未冻结时 P 应为 UNKNOWN 且维度不带分")
    if "必要工具" not in blocked_path["subitems"]["P"]["detail"]:
        problems.append("必要工具缺项时子项 detail 必须点名缺哪一项")
    blocked_rec = score_recovery(
        {"run_id": "R", "task_id": "T", "trace_visibility": "full"},
        process_contract=fake_contract,
    )
    if blocked_rec["status"] != SUBITEM_NA or not blocked_rec.get("deferred_to_judge"):
        problems.append("Trace 可见时失败恢复本轮应记 N/A 并声明改由 Judge 承担")
    ready_contract = {"tasks": {"T": {"scoring_ready": True, "scoring_blocked_by": []}}}
    if contract_state(ready_contract, "T") != (True, []):
        problems.append("合同就绪时应判为可评分")

    # 环境可比门：明确排除 → 寄存器 False；未知 → None，**不得**是 True。
    q_excl = score_run(
        {"run_id": "R", "task_id": "T", "trace_visibility": "full",
         "metrics": {"latency_seconds": 60.0, "billable_tokens": 1000.0}},
        budget={"latency_seconds": 60.0, "billable_tokens": 1000.0},
        process_contract=fake_contract,
    )
    eff_excl = next(d for d in q_excl.dimensions if d["metric_id"] == "L2_EFFICIENCY")
    if eff_excl.get("cross_platform_comparable") is not False:
        problems.append("资产排除跨平台效率时维度必须标 cross_platform_comparable=False")
    if eff_excl["score_0_5"] is None:
        problems.append("环境不可比不等于效率分不存在：单次运行的诊断分仍应给出")
    if not any("不可比" in n for n in q_excl.notes):
        problems.append("排除跨平台效率时必须在 notes 里声明不可排名")
    if q_excl.efficiency_cross_platform_comparable is not False:
        problems.append("运行级结论必须带上效率可比性寄存器")
    if q_excl.process_contract_ready or not q_excl.process_contract_blockers:
        problems.append("合同未就绪时运行级结论必须记下就绪状态与缺项")

    unknown_eff = score_efficiency(
        {"metrics": {"latency_seconds": 60.0, "billable_tokens": 1000.0}},
        {"latency_seconds": 60.0, "billable_tokens": 1000.0},
    )
    if unknown_eff.get("cross_platform_comparable") is not None:
        problems.append("合同未声明可比性时应记 None，不得默认 True")
    if "跨平台效率不可比" in unknown_eff["detail"]:
        problems.append("合同未声明可比性时不得宣称不可比")

    # §12.5：Planning 不是维度，Direct 任务直接 N/A。
    if planning_diagnostic({}, {"expected_mode": "Direct"})["status"] != SUBITEM_NA:
        problems.append("Direct 任务的 Planning 诊断应为 N/A")
    if "planning" in L.L2_METRICS:
        problems.append("Planning 不得进 L2 维度（§12.5）")

    return problems


__all__ = [
    "PATH_TOOL_WEIGHT", "PATH_NODE_WEIGHT",
    "RECOVERY_VERIFY_WEIGHT", "RECOVERY_RESTORE_WEIGHT",
    "EFF_LATENCY_WEIGHT", "EFF_TOKENS_WEIGHT", "EFF_COST_WEIGHT",
    "MAX_SCORE", "PROCESS_STATUS", "PROCESS_CONTRACT_AVAILABLE",
    "QUALITY_FLOOR_NOT_EVALUATED", "EFFICIENCY_NOT_CROSS_PLATFORM_COMPARABLE",
    "CONTRACT_ITEM_BLOCKERS", "WEIGHTS_PROVENANCE", "RECOVERY_DEFERRED_TO_JUDGE",
    "DEGRADABLE_METRICS", "SUBITEM_UNKNOWN", "SUBITEM_NA",
    "score_functional_path", "score_recovery", "score_efficiency",
    "planning_diagnostic", "contract_state", "score_run", "score_runs",
    "ProcessQuality", "selftest",
]
