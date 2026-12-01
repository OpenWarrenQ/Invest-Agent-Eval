# -*- coding: utf-8 -*-
r"""首次失败与恢复明细（确定性，直接读 runlog 的工具调用序列）。

**为什么单独算一遍。** §12.3 的「失败恢复」维度由评委给分，评委在包里看到的是
``tool_calls`` 的 status/error 摘要——那能读出「有没有异常」，读不出「第一次就
失败、第 3 次调用才成功」这种**序列**事实。序列事实是确定性的：不必问评委，也
不该让评委替它猜。本模块把它算成一份可复核的画像，供两处用：

* 评分：:func:`apply_process_penalty` 按 :data:`config.FIRST_FAILURE_PENALTY`
  下调该次运行的正式分，扣几分、为什么，逐条写进 ``RunScore.process_penalty``
  与 ``RunScore.penalty_reason``；
* 报告：工作表 ``24_失败与重试明细`` 与 HTML 过程质量页逐条列出。

**口径只认顺序，不猜意图。**

* 失败 = :func:`eval_suite.layer1.metrics._call_failed`——复用同一个判据，不新造第二套
  「什么算失败」；
* 恢复 = 首次失败之后，**同一个工具**第一次成功的调用；
* ``attempts_to_success`` = 从首次失败到那次成功之间隔了几次调用（1 = 下一次就
  成功）。这就是要记录的「执行几次才成功」；
* Trace 可见性不足时不下判断（``observable=False``，不扣分）：**不可观测不等于
  没失败**，与 §12.3「Trace 不能证明是否为异常时记 HOLD/UNKNOWN」同口径，也与
  「缺失不折 0」的全局约束一致。
"""

from __future__ import annotations

from typing import Any, Mapping

from eval_suite.core import config as C
from eval_suite.layer1.metrics import _call_failed

#: 能支撑「失败序列」判断的 Trace 可见性。其余取值一律不下判断。
_OBSERVABLE = {"full", "complete"}


def _calls(runlog: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [c for c in (runlog.get("tool_calls") or []) if isinstance(c, dict)]


def _subagent_calls(runlog: Mapping[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in ((runlog.get("agents") or {}).get("items") or []):
        if isinstance(item, dict):
            out.extend(c for c in (item.get("tool_calls") or []) if isinstance(c, dict))
    return out


def _tool(call: Mapping[str, Any]) -> str:
    return str(call.get("name") or "")


def _attempts_after(calls: list[dict[str, Any]], index: int) -> int | None:
    """首次失败之后，同一工具第几次调用才成功。``None`` = 之后没再成功过。"""
    tool = _tool(calls[index])
    if not tool:
        # 没有工具名的调用配不上对：按「无法判定恢复」处理，而不是拿空名互配。
        return None
    for offset in range(index + 1, len(calls)):
        if _tool(calls[offset]) == tool and not _call_failed(calls[offset]):
            return offset - index
    return None


def describe(profile: Mapping[str, Any]) -> str:
    """一行中文说明，同时用于报告单元格与扣分理由。"""
    first = profile.get("first_failure") or {}
    if not first:
        return str(profile.get("detail") or "")
    tool = first.get("tool") or "未命名工具"
    why = str(first.get("error") or first.get("status") or "").strip()
    head = f"首次失败：第 {first.get('index')} 次调用 {tool}"
    if why:
        head += f"（{why[:120]}）"
    if profile.get("recovered"):
        attempts = int(profile.get("attempts_to_success") or 0)
        tail = f"其后第 {attempts} 次同工具调用成功（尝试 {attempts} 次才成功）"
    else:
        tail = "该工具此后没有成功调用（未恢复）"
    extras: list[str] = []
    extras.append(f"失败调用 {int(profile.get('failed_call_count') or 0)} 次")
    if int(profile.get("subagent_failed_call_count") or 0) > 0:
        extras.append(f"子 Agent 失败调用 {int(profile['subagent_failed_call_count'])} 次")
    unrecovered = [str(t) for t in (profile.get("unrecovered_tools") or [])]
    if unrecovered:
        extras.append("未恢复工具：" + "、".join(unrecovered))
    return f"{head}；{tail}；" + "；".join(extras)


def profile_failures(runlog: Mapping[str, Any]) -> dict[str, Any]:
    """一次运行的首失败画像。字段见模块文档，全部为可复核的序列事实。"""
    visibility = str(runlog.get("trace_visibility") or "")
    observable = visibility in _OBSERVABLE
    calls = _calls(runlog)
    subagent = _subagent_calls(runlog)
    failed = [i for i, call in enumerate(calls) if _call_failed(call)]

    profile: dict[str, Any] = {
        "observable": observable,
        "trace_visibility": visibility,
        "call_count": len(calls),
        "failed_call_count": len(failed),
        "subagent_call_count": len(subagent),
        "subagent_failed_call_count": sum(1 for c in subagent if _call_failed(c)),
        "first_failure": None,
        "attempts_to_success": None,
        "recovered": None,
        "unrecovered_tools": [],
        "detail": "",
    }

    if not observable:
        profile["detail"] = (
            f"trace_visibility={visibility or '未知'}，不做失败序列判断"
            "（不可观测不等于没失败，不扣分）"
        )
        return profile
    if not calls:
        profile["detail"] = "本题没有工具调用记录"
        return profile
    if not failed:
        profile["detail"] = (
            f"{len(calls)} 次工具调用全部成功"
            + (f"（含子 Agent {len(subagent)} 次）" if subagent else "")
        )
        return profile

    first = failed[0]
    call = calls[first]
    attempts = _attempts_after(calls, first)
    profile["first_failure"] = {
        "index": first + 1,
        "seq": str(call.get("seq") or ""),
        "tool": _tool(call),
        "status": str(call.get("status") or ""),
        "error": str(call.get("error") or "")[:300],
    }
    profile["attempts_to_success"] = attempts
    profile["recovered"] = attempts is not None
    unrecovered: list[str] = []
    for i in failed:
        tool = _tool(calls[i])
        if tool and tool not in unrecovered and _attempts_after(calls, i) is None:
            unrecovered.append(tool)
    profile["unrecovered_tools"] = unrecovered
    profile["detail"] = describe(profile)
    return profile


def penalty_points(profile: Mapping[str, Any]) -> float:
    """按 :data:`config.FIRST_FAILURE_PENALTY` 算这一次运行的扣分（百分制）。"""
    table = C.FIRST_FAILURE_PENALTY
    if not profile.get("observable") or not profile.get("first_failure"):
        return 0.0
    if not profile.get("recovered"):
        points = float(table["unrecovered"])
    else:
        attempts = int(profile.get("attempts_to_success") or 0)
        if attempts <= 1:
            points = float(table["one_try"])
        elif attempts == 2:
            points = float(table["two_tries"])
        else:
            points = float(table["many_tries"])
    if int(profile.get("subagent_failed_call_count") or 0) > 0:
        points += float(table["subagent_extra"])
    return round(min(points, float(table["cap"])), 2)


def penalty_note(profile: Mapping[str, Any]) -> str:
    """扣分理由。**必须带上「档位是否已审批」**——和 HardGate 封顶值同一个规矩：
    读报告的人要能看出这个数是缺省值还是已批准的参数。"""
    points = penalty_points(profile)
    if points <= 0:
        return ""
    approved = "已审批" if C.FIRST_FAILURE_PENALTY_APPROVED else "未审批缺省值"
    return f"首次失败扣分 −{points:g}（{describe(profile)}）；档位来源 首次失败扣分表·{approved}"


def apply_process_penalty(
    score: float | None, profile: Mapping[str, Any]
) -> tuple[float | None, float, str]:
    """``(扣分后得分, 扣了几分, 理由)``。无失败 / 不可观测 / 未评分时原样返回。"""
    points = penalty_points(profile)
    if score is None or points <= 0:
        return score, 0.0, ""
    return round(max(0.0, float(score) - points), 4), points, penalty_note(profile)


def selftest() -> list[str]:
    problems: list[str] = []

    def expect(condition: bool, message: str) -> None:
        if not condition:
            problems.append(message)

    def run(calls: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
        return profile_failures({"tool_calls": calls, "trace_visibility": "full", **extra})

    ok = {"name": "T", "args": "{}", "status": "completed", "error": "", "result": "x"}
    bad = {"name": "T", "args": "{}", "status": "failed", "error": "boom", "result": ""}

    clean = run([ok, ok])
    expect(clean["first_failure"] is None, "全成功被误判为有失败")
    expect(penalty_points(clean) == 0.0, "全成功不该扣分")

    blind = profile_failures({"tool_calls": [bad, ok], "trace_visibility": "answer_only"})
    expect(blind["observable"] is False, "可见性不足应记 observable=False")
    expect(penalty_points(blind) == 0.0, "不可观测不该扣分")

    one = run([bad, ok])
    expect(one["attempts_to_success"] == 1, "下一次成功应记 attempts_to_success=1")
    expect(penalty_points(one) == C.FIRST_FAILURE_PENALTY["one_try"], "一次恢复的档位不对")

    # 中间夹一次**别的工具**的成功调用，才算"隔一次才成功"：同工具紧接着成功
    # 就是 attempts=1，这一条把两种情形分开，免得档位表被读成"失败次数"。
    other = {"name": "U", "args": "{}", "status": "completed", "error": "", "result": "y"}
    two = run([bad, other, ok])
    expect(two["attempts_to_success"] == 2, "隔一次成功应记 2")
    expect(penalty_points(two) == C.FIRST_FAILURE_PENALTY["two_tries"], "两次恢复的档位不对")

    many = run([bad, other, other, ok])
    expect(many["attempts_to_success"] == 3, "隔两次成功应记 3")
    expect(penalty_points(many) == C.FIRST_FAILURE_PENALTY["many_tries"], "多次恢复的档位不对")

    never = run([bad, other])
    expect(never["recovered"] is False, "同工具此后无成功应记未恢复")
    expect(never["unrecovered_tools"] == ["T"], "未恢复工具清单不对")
    expect(penalty_points(never) == C.FIRST_FAILURE_PENALTY["unrecovered"], "未恢复档位不对")

    capped = run([bad], agents={"items": [{"tool_calls": [bad, bad]}]})
    expect(capped["subagent_failed_call_count"] == 2, "子 Agent 失败计数不对")
    expect(penalty_points(capped) == C.FIRST_FAILURE_PENALTY["cap"], "扣分未封顶")

    deducted, points, note = apply_process_penalty(90.0, one)
    expect(deducted == 89.5 and points == 0.5, f"扣分后得分不对：{deducted}/{points}")
    expect("未审批" in note, "扣分理由未标明档位审批状态")
    expect(apply_process_penalty(None, one)[0] is None, "未评分不该被扣成 0")
    expect(apply_process_penalty(0.2, never)[0] == 0.0, "扣分不该把分数压成负数")
    expect(apply_process_penalty(90.0, clean)[1] == 0.0, "无失败不该产出扣分")
    return problems


__all__ = [
    "apply_process_penalty", "describe", "penalty_note", "penalty_points",
    "profile_failures", "selftest",
]