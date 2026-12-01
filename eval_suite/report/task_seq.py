# -*- coding: utf-8 -*-
"""题号（``qNN``）显示：把任务ID 与跑批序号对上。

跑批是按**位置**给轨迹打序号的——``01_跑批trace/<平台>-trace.xlsx`` 一行一个
序号，``run_id`` 的尾段也是它——而报告里只出现 ``PRE-001`` 这样的任务ID。
两者对不上时，拿到一个可疑的数字（某个格子分低、某条轨迹像是串了题）就得靠
题面在 trace 里翻，或者干脆数一遍行。把 ``qNN`` 摆在任务ID 旁边，这一趟来回
就没有了。

题号取自 :attr:`eval_suite.ingest.testset.Question.seq_in_round`：它就是那一个
位置号，也是 ``--select`` / ``--sample`` / 多题集合并之后重排出来的连续序号。
"""
from __future__ import annotations

from typing import Any


def task_seq(results: Any, task_id: str) -> int | None:
    """这道题在本批里是第几题（1-based）；查不到返回 ``None``。

    查不到是正常情况：``manual-report`` 之类回读路径可能没有题集，或这题的
    工作簿缺席。此时**宁可不显示**，也不能拿别的题号顶上——一个错的 ``qNN``
    比没有更糟，它会把读者直接送到另一道题的轨迹上。
    """
    question = (getattr(results, "questions", None) or {}).get(str(task_id))
    seq = getattr(question, "seq_in_round", None)
    if seq is None:
        return None
    try:
        return int(seq)
    except (TypeError, ValueError):
        return None


def seq_tag(results: Any, task_id: str) -> str:
    """``qNN`` 标签；查不到题号时返回空串。"""
    seq = task_seq(results, task_id)
    return f"q{seq:02d}" if seq else ""


def seq_index(results: Any, task_ids: Any) -> dict[str, str]:
    """``任务ID -> qNN`` 查表，喂给 Excel 的「题号」列。"""
    tags: dict[str, str] = {}
    for task_id in task_ids:
        tag = seq_tag(results, task_id)
        if tag:
            tags[str(task_id)] = tag
    return tags
class _SeqQuestion:
    """最小题面：``task_seq`` 只读 ``seq_in_round``。"""

    def __init__(self, seq):
        self.seq_in_round = seq


class _SeqResults:
    """最小结果集：只要 ``questions`` 映射。"""

    def __init__(self, seqs):
        self.questions = {str(k): _SeqQuestion(v) for k, v in seqs.items()}


def selftest() -> list[str]:
    """``qNN`` 映射：有题号就显示，没有就留空——不猜、不顶替。"""
    problems: list[str] = []

    def expect(condition: bool, message: str) -> None:
        if not condition:
            problems.append(message)

    res = _SeqResults({"PRE-001": 25, "LEG-017": 1})
    expect(task_seq(res, "PRE-001") == 25, "题号取值错误")
    expect(seq_tag(res, "PRE-001") == "q25", "qNN 标签应为两位补零")
    expect(seq_tag(res, "LEG-017") == "q01", "个位题号没有补零")
    expect(seq_tag(res, "缺-001") == "", "查不到题号时不应凭空造一个")
    expect(task_seq(res, "缺-001") is None, "查不到题号应返回 None")
    expect(seq_index(res, ["PRE-001", "LEG-017", "缺-001"])
           == {"PRE-001": "q25", "LEG-017": "q01"},
           "题号清单漏掉或混入了不该有的题")
    expect(seq_tag(_SeqResults({"A": None}), "A") == "", "seq 为空时不应显示 qNone")
    expect(seq_tag(_SeqResults({"A": "误"}), "A") == "",
           "非数字 seq 不应直接拼进标签")
    return problems
