"""Objective, non-LLM measurements: time, tokens, cost, tool behaviour.

These are reported alongside the judged dimensions because the comparison
question is not only "how good was the answer" but "at what cost and through
what tool path".  Every number here comes from recorded telemetry; nothing is
estimated except cost, which is flagged when the price is unknown.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable

from eval_suite.core import config
from eval_suite.ingest.runlog import fresh_and_cached

#: ``状态`` vocabularies.  Matched as substrings, not by equality: the runners
#: qualify the status (``完成(有告警)``) and a run that finished with a warning
#: is still a run that finished.  Failure tokens are tested first so that
#: ``未完成`` -- which contains ``完成`` -- stays a failure.
_OK_TOKENS = ("成功", "完成", "ok", "success", "done", "completed")
# "无进展"：DSH 空转看门狗给的状态（``空转无进展``）。它不含任何 _OK_TOKENS，
# 本来就会落到 False；显式列出来是为了不让后来手把它当成「未知所以算成功」。
_FAIL_TOKENS = ("失败", "超时", "异常", "未完成", "无进展",
               "fail", "error", "timeout", "aborted", "cancel")

#: 状态里出现这些字样 = 这一格**不是**「模型答不出来」，而是外部资源不可用：
#: 请求压根没被受理（网关余额不足 ``code=100019``，assistant 正文为空、token 全 0）。
#: 各 runner 的 ``DEFERRED_MARKERS`` 与此同源，改一处必须改多处，
#: 否则同一份轨迹在补跑侧和评分侧会各读一套。口径：
#:
#:   - **不算成功**：``status_is_ok`` 仍返回 False，不拿它去粉饰成功率；
#:   - **也不算失败**：不进 ``pipeline.exhausted_attempts_gate`` 那条封顶 HardGate，
#:     不参与「这个平台对这道题就是答不出来」的推断——那是平台能力问题，
#:     这是账户余额问题，两件事记进一个账本会直接把平台排名读错；
#:   - **永远可补跑**：``pipeline.repair_gaps`` 让这类格子不受补跑轮数上限约束，
#:     充值后一次 ``repair --missing-only`` 就能把它们捞回来。
_DEFERRED_TOKENS = ("余额不足", "insufficient balance", "insufficient_quota",
                    "quota exceeded", "欠费")


#: 「跑批环境/配置不可用」的特征串：网关不认钉住的模型名（``--model`` 写错、
#: 网关目录里没有这个模型、当前 key 没有访问权限）。它与**余额不足**是同一族：
#: 这一格压根没走到模型（assistant 正文为空、token 全 0），所以口径也一致——
#:   - 不算成功，也不拿它粉饰成功率；
#:   - **不算平台作答失败**：不进 ``pipeline.exhausted_attempts_gate`` 那条封顶
#:     HardGate。那是平台能力问题，这是跑批配置问题；
#:   - 修好配置后必须补跑，而且补跑不该把同题跑好的几家跟着重买一遍。
#: 20261027-130211 实测：``[models.gold].pin = 'claude-haiku-5-5'`` 本机网关不认，
#: Claude 那格 5 秒即 ``unrecognized_model`` 错误终止，被当成平台失败 → 同题三家
#: 陪着重发 723 秒 → 动态 Gold 也取不到，整批准入 BLOCKED。
_CONFIG_FAULT_TOKENS = (
    "配置错误", "模型不可用", "unrecognized_model", "model not found",
    "model does not exist", "may not exist or you may not have access",
    "no access to", "无权访问模型",
)


def status_is_deferred(status: str) -> bool:
    """状态是否表示「外部资源不可用」（非作答失败；充值后必须补跑）。"""
    text = (status or "").strip().lower()
    return any(token in text for token in _DEFERRED_TOKENS)


def status_is_config_fault(status: str) -> bool:
    """状态是否表示「跑批环境/配置不可用」（非作答失败；修好后必须补跑）。"""
    text = (status or "").strip().lower()
    return any(token in text for token in _CONFIG_FAULT_TOKENS)


def status_is_external_fault(status: str) -> bool:
    """「外部原因、与平台作答无关」的总口径：余额不足 **或** 环境/配置不可用。

    两处必须判**同一个**口径：``pipeline._cell_health`` 决定「算不算平台失败」，
    ``pipeline._external_only`` 决定「补跑时要不要整题重发、占不占补跑轮数」。
    """
    return status_is_deferred(status) or status_is_config_fault(status)


def status_is_ok(status: str) -> bool:
    """Whether a runner-reported status means the task was answered."""
    text = (status or "").strip().lower()
    if not text:
        return False
    if any(token in text for token in _FAIL_TOKENS):
        return False
    return any(token in text for token in _OK_TOKENS)


#: 返回体里装「数据记录」的数组字段名。见 ``is_empty_result``。
_DATA_ARRAY_KEYS = ("results", "data", "rows", "list", "items", "records",
                    "resources", "content", "tables")


def _payload_is_empty(obj: Any) -> bool:
    """递归判断一个已解析的返回体是否不含任何数据。

    标量字段（``code`` / ``count`` / ``status``）不参与判断——``{"code": 0}``
    意思是「调用成功」，不是「有数据」。字段名落在 ``_DATA_ARRAY_KEYS`` 里的
    数值（如 ``{"count": 0}``）才算数据量，参与判断。
    """
    if obj is None:
        return True
    if isinstance(obj, str):
        return not obj.strip()
    if isinstance(obj, (list, tuple, set)):
        return len(obj) == 0
    if isinstance(obj, dict):
        vals = [v for k, v in obj.items()
                if not isinstance(v, (int, float, bool)) or k in _DATA_ARRAY_KEYS]
        # 只剩标量字段的返回体不算「空结果」：它没承诺过数据。
        if not vals:
            return False
        return all(_payload_is_empty(v) for v in vals)
    return False


def is_empty_result(text: str) -> bool:
    """工具返回体是否「调用成功、但没查到数据」。

    回收卡第十节要 ``空结果次数``。判定收得很窄，宁可漏计不误计：

    ① 去空白后为空串；
    ② 能解析成 JSON，且其数据字段全空（``{"code":0,"results":[]}``、
       ``{"resources":[]}``）；
    ③ ②的嵌套变体——MCP 把载荷塞在 ``content[].text`` 的字符串里
       （Codex 的 ``list_mcp_resources`` 就是这样）。

    **已知的漏计**：``{"code":0,"results":[{"api_name":"机构评级",
    "table_markdown":""}]}``——「有记录、但表是空的」不计入，因为判它空要先认定
    哪些字段算数据，那是猜。同理不做关键词猜测（``未找到`` 可能是答案正文的引用）。

    截断过的单元格（``…[已截断]``）解析不出 JSON，自然返回 False——不会把「读不全」
    当成「空」。
    """
    t = (text or "").strip()
    if not t:
        return True
    if t[0] not in "{[":
        return False
    try:
        obj = json.loads(t)
    except (ValueError, TypeError):
        return False
    # MCP 信封：{"content":[{"type":"text","text":"{\"resources\":[]}"}]}
    if isinstance(obj, dict) and isinstance(obj.get("content"), list):
        inner = []
        for part in obj["content"]:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                try:
                    inner.append(json.loads(part["text"]))
                except (ValueError, TypeError):
                    inner.append(part["text"])
        if inner and all(_payload_is_empty(x) for x in inner):
            return True
    return _payload_is_empty(obj)


def count_same_arg_repeats(calls: Iterable[dict[str, Any]]) -> int:
    """同参重调次数——同一工具用**完全相同的入参**再调一次的次数。

    回收卡要的是 ``重试次数``，但这个数是**下界**，不是它。实测本批 381 次父会话
    调用里，入参逐字重复的只有 1 次：Agent 重试时普遍会改写 query 措辞（DSH q08
    子 Agent 里同一条查询重发时被加了不同的前缀）。用文本相似度去猜「这算重试」
    就是猜，所以这里只认逐字相同，并把字段名如实写成「同参重调」而不是「重试」。

    入参归一化只折叠空白并转小写——JSON 的缩进差异不算换了查询。空入参的重复
    **不计**：无参工具轮询调用（列资源、看状态）本来就反复调，算进重试会虚高。
    """
    seen: dict[tuple[str, str], int] = {}
    for call in calls:
        args = _norm_args(call.get("args"))
        if not args:
            continue
        key = (str(call.get("name") or ""), args)
        seen[key] = seen.get(key, 0) + 1
    return sum(n - 1 for n in seen.values() if n > 1)


def _norm_args(value: Any) -> str:
    """折叠空白 + 小写。见 ``count_same_arg_repeats`` 的口径说明。"""
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()


@dataclass
class RunMetrics:
    harness: str
    task_id: str
    run_id: str
    status: str = ""
    ok: bool = False

    latency_seconds: float | None = None
    input_tokens: float | None = None
    output_tokens: float | None = None
    cached_read_tokens: float | None = None
    reasoning_tokens: float | None = None
    total_tokens: float | None = None
    #: 父会话 + 子 Agent 的合计可计费量——「完成这道题总共花了多少」。这是报告与
    #: efficiency 预算用的口径；下面两个分解列只为审计。
    billable_tokens: float | None = None
    billable_tokens_parent: float | None = None
    billable_tokens_subagent: float | None = None
    subagent_tokens: float | None = None
    subagent_tool_calls: float | None = None
    subagent_count: int = 0

    tool_calls: int = 0
    tool_failures: int = 0
    #: 调用结果计数。口径与判定理由见本模块的 ``is_empty_result`` /
    #: ``count_same_arg_repeats``。**故意不进 ``judge._METRICS_PACKET_KEYS``**：
    #: 这三个数是审计量，进包会让评分包字节变化、整批准则缓存作废，
    #: 而评委已经能从 tool_calls 的 status/error 看出同样的行为。
    tool_success_count: int = 0
    tool_empty_count: int = 0
    #: 同参重调次数，是「重试」的**下界**，不是重试次数。与上面已在包里露出的
    #: ``retries``（澄清轮次）是两回事，别混用。
    tool_retries: int = 0
    #: 子 Agent 逐次调用的同款计数。``subagent_tool_calls``（总数）另有出处，
    #: 来自 ``telemetry``，这里不重复声明。
    subagent_tool_failures: int = 0
    subagent_tool_success_count: int = 0
    subagent_tool_empty_count: int = 0
    subagent_tool_retries: int = 0
    tool_names: list[str] = field(default_factory=list)
    rounds: float | None = None
    retries: float = 0.0

    artifact_count: int = 0
    error_count: int = 0

    cost_cny: float | None = None
    cost_model: str = ""
    cost_priced: bool = False

    #: Populated later by the scoring layer.
    efficiency_budget: dict[str, Any] | None = None
    efficiency_utilization: dict[str, float] = field(default_factory=dict)

    @property
    def tool_success_rate(self) -> float | None:
        if self.tool_calls <= 0:
            return None
        return (self.tool_calls - self.tool_failures) / self.tool_calls

    def to_json(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["tool_success_rate"] = self.tool_success_rate
        return payload


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def estimate_cost(
    input_tokens: float | None,
    output_tokens: float | None,
    cached_read_tokens: float | None,
    harness: str,
    model_hint: str | None = None,
    subagent_tokens: dict[str, Any] | None = None,
) -> tuple[float | None, str, bool]:
    """Estimated CNY cost, the model used, and whether a price was known.

    三档价目直接来自 ``config.UNIFIED_MODEL_PRICE_CNY_PER_MTOK``：推理输入、
    推理输出、**输入缓存命中**（0.04，独立一档，不是输入价的 25%）。整套假设
    记在报告里，不藏着。fresh/cached 的拆分仍走 ``runlog.fresh_and_cached``，
    保证「可计费量」和「价钱」对 fresh 的定义不会各说各话。

    ``subagent_tokens`` is the ``agents.tokens`` block; when present its cost is
    added, so a platform that fans out is not billed as if it only ran the
    parent.  Sub-agents are priced with the **parent's** model — the runners do
    not report a per-sub-agent model, and this assumption is stated in the
    report rather than hidden.
    """
    model = (model_hint or config.HARNESS_DEFAULT_MODEL.get(harness, "")).strip()
    price = config.price_for(model)
    if price is None:
        return None, model, False

    def _rate(fresh: float, cached: float, output: float) -> float:
        # 缓存命中价缺项时按输入价计（配置文件里没写这一档 = 没给这个折扣，
        # 不是「免费」）。单价表由 ``[pricing]`` 提供，见 ``config`` 顶部说明。
        cached_rate = price.get("input_cached", price.get("cached_input", price["input"]))
        return (
            fresh * price["input"] / 1_000_000
            + cached * float(cached_rate) / 1_000_000
            + output * price["output"] / 1_000_000
        )

    fresh, cached = fresh_and_cached(input_tokens, cached_read_tokens)
    cost = _rate(fresh, cached, output_tokens or 0.0)

    if subagent_tokens:
        sub_fresh, sub_cached = fresh_and_cached(
            subagent_tokens.get("input"), subagent_tokens.get("cached_read"))
        cost += _rate(sub_fresh, sub_cached, subagent_tokens.get("output") or 0.0)

    return round(cost, 6), model, True


def _call_failed(call: dict[str, Any]) -> bool:
    """一次工具调用是否算失败。错误文本非空，或状态落不在 ``status_is_ok`` 的词表里。"""
    if (call.get("error") or "").strip():
        return True
    call_status = str(call.get("status") or "").strip()
    return bool(call_status) and not status_is_ok(call_status)


def _outcome_counts(calls: list[dict[str, Any]]) -> dict[str, int]:
    """一组工具调用的结果计数。父会话和子会话共用，口径必须一致才可比。"""
    failures = sum(1 for c in calls if _call_failed(c))
    return {
        "total": len(calls),
        "failures": failures,
        # 「成功」= 未判失败。未收尾的调用（状态 ``未收尾``）算失败侧，不算成功。
        "success": len(calls) - failures,
        "empty": sum(1 for c in calls if not _call_failed(c) and is_empty_result(
            str(c.get("result") or ""))),
        "repeats": count_same_arg_repeats(calls),
    }


def metrics_from_runlog(runlog: dict[str, Any]) -> RunMetrics:
    telemetry = runlog.get("telemetry") or {}
    metrics = runlog.get("metrics") or {}
    tool_calls = runlog.get("tool_calls") or []
    status = str(runlog.get("status") or "")
    reply = str((runlog.get("final_output") or {}).get("reply") or "")

    parent = _outcome_counts(tool_calls)
    failures = parent["failures"]

    # 子 Agent 的逐次调用挂在 agents.items[*].tool_calls（新工作表才有）。
    # 表缺失时 items 的 tool_calls 是空列表，这里的计数就是 0——注意这**不是**
    # 「子 Agent 没调工具」，那个区分靠 agents.items 是否在，见报告层的取数。
    sub_calls: list[dict[str, Any]] = []
    for item in ((runlog.get("agents") or {}).get("items") or []):
        sub_calls.extend(item.get("tool_calls") or [])
    sub = _outcome_counts(sub_calls)

    # A run that produced no answer is not a success however it was stamped:
    # an empty reply means the harness delivered nothing for the task, and
    # counting it as OK would flatter the success rate.
    ok = status_is_ok(status) and bool(reply.strip())
    if not status:
        ok = bool(reply.strip())

    result = RunMetrics(
        harness=str(runlog.get("harness") or ""),
        task_id=str(runlog.get("task_id") or ""),
        run_id=str(runlog.get("run_id") or ""),
        status=status,
        ok=ok,
        latency_seconds=_number(metrics.get("latency_seconds")),
        input_tokens=_number(telemetry.get("input_tokens")),
        output_tokens=_number(telemetry.get("output_tokens")),
        cached_read_tokens=_number(telemetry.get("cached_read_tokens")),
        reasoning_tokens=_number(telemetry.get("reasoning_tokens")),
        total_tokens=_number(telemetry.get("total_tokens")),
        billable_tokens=_number(metrics.get("billable_tokens")),
        billable_tokens_parent=_number(metrics.get("billable_tokens_parent")),
        billable_tokens_subagent=_number(metrics.get("billable_tokens_subagent")),
        subagent_tokens=_number(telemetry.get("subagent_tokens")),
        subagent_tool_calls=_number(telemetry.get("subagent_tool_calls")),
        subagent_count=int((runlog.get("agents") or {}).get("subagent_count") or 0),
        tool_calls=len(tool_calls) or int(_number(metrics.get("tool_calls")) or 0),
        tool_failures=failures,
        tool_success_count=parent["success"],
        tool_empty_count=parent["empty"],
        tool_retries=parent["repeats"],
        subagent_tool_failures=sub["failures"],
        subagent_tool_success_count=sub["success"],
        subagent_tool_empty_count=sub["empty"],
        subagent_tool_retries=sub["repeats"],
        tool_names=[str(c.get("name") or "") for c in tool_calls if c.get("name")],
        rounds=_number(telemetry.get("rounds")),
        retries=float(_number(metrics.get("retries")) or 0.0),
        artifact_count=len(runlog.get("artifacts") or []),
        error_count=len([e for e in (runlog.get("errors") or []) if e]),
    )
    cost, model, priced = estimate_cost(
        result.input_tokens, result.output_tokens, result.cached_read_tokens, result.harness,
        # Prefer the model the runner actually reported; the configured control
        # condition is only a fallback for runners that do not record one.
        model_hint=str(telemetry.get("model") or "").strip() or None,
        subagent_tokens=(runlog.get("agents") or {}).get("tokens"),
    )
    result.cost_cny, result.cost_model, result.cost_priced = cost, model, priced
    return result


def utilization(metrics: RunMetrics, budget: dict[str, Any] | None) -> dict[str, float]:
    """``actual / reference`` per metric; missing telemetry is simply absent."""
    if not budget:
        return {}
    actuals = {
        "latency_seconds": metrics.latency_seconds,
        "tool_calls": float(metrics.tool_calls) if metrics.tool_calls else None,
        "billable_tokens": metrics.billable_tokens,
        "retries": metrics.retries,
    }
    out: dict[str, float] = {}
    for key, limit in budget.items():
        if limit is None:
            continue
        actual = actuals.get(key)
        if actual is None:
            continue
        if float(limit) <= 0:
            out[key] = 1.0 if actual <= 0 else float("inf")
        else:
            out[key] = round(actual / float(limit), 4)
    return out


def cohort_reference(rows: Iterable[RunMetrics]) -> dict[str, float]:
    """Best observed value per metric across the cohort (diagnostic only).

    Recorded so a reviewer can see the relative spread, but deliberately not
    used for scoring: with three platforms a relative baseline would hand the
    best platform a fixed 1.0 and reward nothing.
    """
    rows = list(rows)
    reference: dict[str, float] = {}
    for key in ("latency_seconds", "tool_calls", "billable_tokens", "retries"):
        values = [
            getattr(row, key) for row in rows
            if getattr(row, key) is not None and getattr(row, key) > 0
        ]
        if values:
            reference[key] = min(values)
    return reference


def aggregate(rows: Iterable[RunMetrics]) -> dict[str, Any]:
    """Platform-level roll-up of the objective measurements."""
    rows = list(rows)
    if not rows:
        return {}

    def total(key: str) -> float:
        return sum(float(getattr(r, key) or 0.0) for r in rows)

    def mean(key: str) -> float | None:
        values = [float(getattr(r, key)) for r in rows if getattr(r, key) is not None]
        return round(sum(values) / len(values), 3) if values else None

    def mean_billable() -> float | None:
        """每题**全部消耗**的均值：父会话 + 子 Agent 的可计费量。

        ⚠️ **不要再加 ``subagent_tokens``**：``billable_tokens`` 在归一化层就已经
        是 ``billable_tokens_parent + billable_tokens_subagent``（``runlog`` 的
        ``billable_tokens_total``），子 Agent 的量**已经含在里面**。
        ``subagent_tokens`` 是子会话的**原始总量**（含缓存命中），再相加是重复
        计数——实测 ``Codex-LEG-033`` 父会话只花 2,121、子会话 492,114，合计
        494,235；再加一次 ``subagent_tokens`` 2,194,002 会把这道题虚报 5 倍。
        它只用来在报告里单列「其中子 Agent」做分解。

        为什么不直接用平台自报的 ``total_tokens``：那个字段三家口径不一致，
        横比是错的（2026-10-13 实测，本批 12 题）：

        - 部分 runner —— 上报 ``总Token = 输入 + 输出 + 缓存读 + 缓存写``（自行按
          这个式子合成），**且不含子 Agent**。
        - DSH —— assistant usage 三件套相加，**不含** ``cache_write``，**不含子 Agent**。
          ``IRAB-001`` 子 Agent 实际烧掉 3,618,687 token，父会话表里一个数字都没体现。
        - Codex —— 累计 ``input + output + cache_write``。它的 ``cached_input_tokens``
          是 ``input_tokens`` 的**子集**（实测 ``input > cached``，因为 ``input`` 是
          上一轮 ``total_token_usage`` 与增量之和），所以合计是真·总量、量级本就最大；
          但同样**不含子 Agent**（``LEG-027`` 父 3,506,906，子会话单独另有消耗）。

        同一道题因此被量成两个量级：``LEG-027`` Codex 报 3,506,906、DSH 报 860,585，
        差 4 倍主要是口径差而不是消耗差。更糟的是**同一平台内部也不自洽**：DSH
        ``LEG-017`` 报 77,807，而它自己的输入输出缓存三列只有 66,504 + 1,063 + 10,240
        = 67,807，对不上（10,000 的缺口来自 usage 缺字段，见 ``_billable`` 的兜底）。

        所以这个均值改用**我们自己推导**的可计费量：``fresh + output``（缓存命中
        按原价计入意味着「重新灌一遍上下文要多少钱」，比 ``billable`` 更保守），
        父会话与子 Agent 相加——也就是现成的 ``billable_tokens``。推导式三家一致，
        且子 Agent 消耗不再凭空消失。
        """
        values = [float(r.billable_tokens or 0.0) for r in rows]
        return round(sum(values) / len(values), 3) if values else None

    priced = [r for r in rows if r.cost_priced]
    # 「总工具调用数」= 父会话 + 子 Agent。层 1 的 ``tool_calls`` 只数父会话，子会话
    # 另记在 ``subagent_tool_calls``；报告里「取数工具调用数」是父+子，若这一行只算
    # 父会话，就会出现「取数 > 总调用」这种自相矛盾的读法。Layer 2 的 T（工具成功率）
    # 本来就是父+子（``tool_matching.run_tool_calls``），这里统一成同一口径。
    tool_total = total("tool_calls") + total("subagent_tool_calls")
    tool_failed = total("tool_failures") + total("subagent_tool_failures")
    return {
        "运行数": len(rows),
        "成功运行数": sum(1 for r in rows if r.ok),
        "成功率": round(sum(1 for r in rows if r.ok) / len(rows), 4),
        "平均耗时(秒)": mean("latency_seconds"),
        "总耗时(秒)": round(total("latency_seconds"), 1),
        "平均总Token（父+子）": mean_billable(),
        # 平台自报的 ``总Token`` 均值：**不是横比值**，三家口径不同、且都不含子
        # Agent（原因见 ``mean_billable`` 的 docstring）。留作逐平台内部趋势用。
        "平均总Token(平台自报)": mean("total_tokens"),
        "总Token(平台自报)": total("total_tokens"),
        # 可计费合计 = 父 + 子（口径见 RunMetrics.billable_tokens）。后面两列是
        # 分解，用来核对「合计变大了」到底大在子 Agent 上还是父会话上。
        "总可计费Token": total("billable_tokens"),
        "总可计费Token(父会话)": total("billable_tokens_parent"),
        "总可计费Token(子Agent)": total("billable_tokens_subagent"),
        "总Token(子Agent)": total("subagent_tokens"),
        "子Agent工具调用数": total("subagent_tool_calls"),
        "总工具调用数": tool_total,
        "工具成功率": (
            round((tool_total - tool_failed) / tool_total, 4) if tool_total else None
        ),
        "平均轮次": mean("rounds"),
        "总重试次数": total("retries"),
        "产物总数": total("artifact_count"),
        "错误记录总数": total("error_count"),
        "总成本(CNY)": round(sum(r.cost_cny for r in priced), 4) if priced else None,
        "成本覆盖运行数": len(priced),
    }
