# -*- coding: utf-8 -*-
"""按题剔除的报告视图（``--exclude-tasks``）。

有些题这一批就不该进结论：轨迹是从别的批次串进来的、题面与作答对不上。留着
它们，平台排名会被几道不可信的题拖偏。**只删报告里的行、不删参与汇总的记录**
是不行的——排名照样是错的；所以剔除落在**装载阶段**：``EvalResults.records``
一去掉，平台均值、排名、逐题矩阵、过程质量并表这些派生量就跟着少算那几道题。

各层产物里按题 / 按运行平铺的明细要一起摘。报告里的相对比较（Layer 1B）、
一致性复核（Layer 1C）、逐维就绪（Layer 3A）都是直接读各自 JSON 的，不摘就会
以「已剔除」的名义漏出来。两处**不摘**，各有理由：

* Layer 2 的过程明细不用管——它按 ``records`` 的 ``run_id`` 并表，records 少了
  它自然跟着少（见 ``report_html._layer2_view``、``report_excel._layer2_rows``）；
* Layer 3B 也不摘——它审的是「这份评测有没有按冻结合同做完」，是批级结论，
  不逐题。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping

#: ``--exclude-tasks`` 的分隔符：半角 / 全角逗号、顿号、空白都认，免得因为
#: 从表格里粘出来的是全角标点而少剔了一道题（少剔是静默的，最不该发生）。
_SPLIT = re.compile(r"[,\s，、]+")


def parse_excluded(spec: Any) -> list[str]:
    """把 ``--exclude-tasks`` 解析成任务ID 列表（保序去重）。"""
    text = str(spec or "").strip()
    if not text:
        return []
    ordered: list[str] = []
    for chunk in _SPLIT.split(text):
        chunk = chunk.strip()
        if chunk and chunk not in ordered:
            ordered.append(chunk)
    return ordered


@dataclass(frozen=True)
class Exclusion:
    """一次剔除的完整口径：哪些题、以及这些题名下的哪些运行。"""

    tasks: frozenset[str] = field(default_factory=frozenset)

    @classmethod
    def from_spec(cls, spec: Any) -> "Exclusion":
        return cls(frozenset(parse_excluded(spec)))

    def __bool__(self) -> bool:
        return bool(self.tasks)

    def keeps_task(self, task_id: Any) -> bool:
        return str(task_id or "") not in self.tasks

    def keeps_run(self, run_id: Any) -> bool:
        """``run_id`` 形如 ``<平台>-<任务ID>-<NNN>``，而平台名自己带连字符
        （``OpenClaw-Codex``），按位置切不可靠。这里用「``-<任务ID>-``」整体匹配：
        任务ID 里本来就有连字符，不存在把另一道题的运行误判进来的可能。
        """
        text = f"-{run_id}-"
        return not any(f"-{task}-" in text for task in self.tasks)


def filter_comparison(payload: Mapping[str, Any], exclusion: Exclusion):
    """Layer 1B 比较产物：``groups`` 按题摘，``identity_map`` 同步摘。

    报告里的「14_相对比较」「15_listwise计分板」都从这里重建，摘掉 groups
    之后 ``build_view`` 自然只统计剩下的题。
    """
    if not payload or not exclusion:
        return payload, 0
    groups = list(payload.get("groups") or [])
    kept = [g for g in groups if exclusion.keeps_task(g.get("task_id"))]
    dropped = len(groups) - len(kept)
    if not dropped:
        return payload, 0
    out = dict(payload)
    out["groups"] = kept
    identity = payload.get("identity_map")
    if isinstance(identity, Mapping):
        out["identity_map"] = {
            key: value for key, value in identity.items()
            if exclusion.keeps_task(key)
        }
    return out, dropped


def filter_consistency(payload: Mapping[str, Any], exclusion: Exclusion):
    """Layer 1C 一致性复核：``verdicts`` / ``anomalies`` 按题摘。

    这两串是 Excel「08_相对比较一致性复核」的直接来源。不摘的话，被剔除的题会
    剩下一行**绝对分列全空**的条目——比多一行更容易被误读成「数据丢了」。
    """
    if not payload or not exclusion:
        return payload, 0
    verdicts = list(payload.get("verdicts") or [])
    anomalies = list(payload.get("anomalies") or [])
    kept_verdicts = [v for v in verdicts if exclusion.keeps_task(v.get("task_id"))]
    kept_anomalies = [a for a in anomalies if exclusion.keeps_task(a.get("task_id"))]
    dropped = (len(verdicts) - len(kept_verdicts)) + (len(anomalies) - len(kept_anomalies))
    if not dropped:
        return payload, 0
    out = dict(payload)
    out["verdicts"] = kept_verdicts
    out["anomalies"] = kept_anomalies
    return out, dropped


def _keeps_check(check: Mapping[str, Any], exclusion: Exclusion) -> bool:
    task_id = str(check.get("task_id") or "")
    run_id = str(check.get("run_id") or "")
    if task_id and not exclusion.keeps_task(task_id):
        return False
    if run_id and not exclusion.keeps_run(run_id):
        return False
    return True


def filter_layer3a(payload: Mapping[str, Any], exclusion: Exclusion):
    """Layer 3A 准入：逐运行的检查与就绪矩阵按运行摘。

    批级检查（``run_id`` / ``task_id`` 都为空）留着——它们审的是整批的资产与
    流程，不属于任何一道题，摘掉反而会让「准入」这一页对不上它自己的总数。
    """
    if not payload or not exclusion:
        return payload, 0
    checks = list(payload.get("checks") or [])
    kept = [c for c in checks if _keeps_check(c, exclusion)]
    dropped = len(checks) - len(kept)
    out = dict(payload)
    if dropped:
        out["checks"] = kept
    for key in ("run_readiness", "metric_readiness"):
        block = payload.get(key)
        if isinstance(block, Mapping):
            filtered = {k: v for k, v in block.items() if exclusion.keeps_run(k)}
            if len(filtered) != len(block):
                out[key] = filtered
    return out, dropped


def describe(exclusion: Exclusion, results: Any) -> str:
    """人话交代这次剔了哪些题、还剩多少——不留痕的剔除等于静默改分母。"""
    tasks = sorted(exclusion.tasks)
    kept = {str(r.task_id) for r in (getattr(results, "records", None) or [])}
    return (f"剔除 {len(tasks)} 道题（{'、'.join(tasks)}）："
            f"剩余 {len(kept)} 道题 / "
            f"{len(getattr(results, 'records', None) or [])} 条运行")
class _ExRec:
    """最小运行记录：``describe`` 只读 ``task_id``。"""

    def __init__(self, task_id):
        self.task_id = task_id


class _ExResults:
    def __init__(self, task_ids):
        self.records = [_ExRec(t) for t in task_ids]


def selftest() -> list[str]:
    """按题剔除：分隔符、run_id 连字符、三层产物摘链，漏一处就静默改分母。"""
    problems: list[str] = []

    def expect(condition: bool, message: str) -> None:
        if not condition:
            problems.append(message)

    expect(parse_excluded("A-1, B-2、C-3 D-4") == ["A-1", "B-2", "C-3", "D-4"],
           "半角/全角分隔符解析不全")
    expect(parse_excluded("A-1,A-1") == ["A-1"], "重复任务ID没有去重")
    expect(parse_excluded("   ") == [], "空白串应解析为空清单")

    ex = Exclusion.from_spec("V22-014, LEG-018")
    expect(bool(ex), "非空剔除清单 __bool__ 为假")
    expect(not bool(Exclusion.from_spec("")), "空剔除清单 __bool__ 为真")
    expect(ex.keeps_task("V22-014") is False, "被剔除的题没有被拦住")
    expect(ex.keeps_task("V22-024") is True, "误伤了不在清单里的题")
    expect(ex.keeps_run("OpenClaw-Codex-V22-014-003") is False,
           "OpenClaw-Codex 平台的 run_id 没有被识别（平台名自带连字符）")
    expect(ex.keeps_run("OpenClaw-Codex-V22-024-003") is True, "相邻题号被误判为剔除")
    expect(ex.keeps_run("Claude-V22-014-003") is False, "普通平台 run_id 匹配失败")

    payload = {"groups": [{"task_id": "V22-014"}, {"task_id": "OK-1"}],
               "identity_map": {"V22-014": 1, "OK-1": 2}}
    filtered, dropped = filter_comparison(payload, ex)
    expect(dropped == 1, "1B groups 摘链计数错误")
    expect([g["task_id"] for g in filtered["groups"]] == ["OK-1"], "1B groups 没摘干净")
    expect(set(filtered["identity_map"]) == {"OK-1"}, "1B identity_map 没跟着摘")

    cpayload = {"verdicts": [{"task_id": "LEG-018"}, {"task_id": "OK-1"}],
                "anomalies": [{"task_id": "LEG-018"}]}
    filtered, dropped = filter_consistency(cpayload, ex)
    expect(dropped == 2, "1C 摘链计数错误")
    expect([v["task_id"] for v in filtered["verdicts"]] == ["OK-1"], "1C verdicts 没摘干净")
    expect(filtered["anomalies"] == [], "1C anomalies 没摘干净")

    apayload = {
        "checks": [{"task_id": "V22-014", "run_id": "OpenClaw-Codex-V22-014-003"},
                   {"task_id": "", "run_id": ""},
                   {"task_id": "OK-1", "run_id": "Claude-OK-1-001"}],
        "run_readiness": {"OpenClaw-Codex-V22-014-003": {}, "Claude-OK-1-001": {}},
        "metric_readiness": {"OpenClaw-Codex-V22-014-003": {}},
    }
    filtered, dropped = filter_layer3a(apayload, ex)
    expect(dropped == 1, "3A 摘链计数错误")
    expect(len(filtered["checks"]) == 2, "3A checks 摘链后条数错误")
    expect(filtered["checks"][0]["task_id"] == "", "3A 批级检查被误摘")
    expect(set(filtered["run_readiness"]) == {"Claude-OK-1-001"}, "3A run_readiness 没摘")
    expect(filtered["metric_readiness"] == {}, "3A metric_readiness 没摘")

    same, dropped = filter_comparison(payload, Exclusion.from_spec(""))
    expect(same is payload and dropped == 0, "空清单不应改动 1B 产物")

    summary = describe(ex, _ExResults(["V22-014", "OK-1", "OK-2"]))
    expect(summary.startswith("剔除 2 道题"), "describe 摘要格式不对")
    expect("剩余 3 道题" in summary, "describe 剩余题数不对")
    return problems
