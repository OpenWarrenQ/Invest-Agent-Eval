# -*- coding: utf-8 -*-
"""交付文件名（``Agent_Harness横评…``）的唯一出处。

历史上报告与明细各自拼名字，前缀跟着题集文件名走。结果 ``06_评测结果/`` 里
``Smoke12_…-三视角评测报告.html`` 与 ``…-视角一结果明细-20261027-165317.xlsx``
混着排：既看不出属于哪一批、也排不到一起。这里把「前缀 + 题集标签 + 批次 +
（用途）」定成一条规则，所有对外交付都从这里取名字。

产出（以 3 份题集合并评测为例）::

    Agent_Harness横评_<首份题集_等3份>_<批次>（主报告）.html
    Agent_Harness横评_<首份题集_等3份>_<批次>（三视角报告）.html
    Agent_Harness横评_<首份题集_等3份>_<批次>（评测结果）.xlsx  # 单份，P0/P1/P2 全在里面
"""
from __future__ import annotations

#: 对外交付文件名的固定前缀。**不要在别处再拼一次**——两处各拼一次，
#: 迟早有一处先改、另一处不改，文件名又会长歪。
REPORT_STEM_PREFIX = "Agent_Harness横评"

#: 两个审阅视角的中文名。``审阅一`` = 原始口径演变来的（含执行效率）那份网格，
#: ``审阅二`` = 排除执行效率的那份。**输入**文件可能是历史名「视角一／视角二」，
#: 识别函数两种都要认，见 :func:`eval_suite.report.manual_fixes.infer_perspective`。
PERSPECTIVE_CN = {"P1": "审阅一", "P2": "审阅二"}

#: 交付用途后缀（写进全角括号里）。
KIND_MAIN = "主报告"
KIND_THREE_VIEWS = "三视角报告"
KIND_RESULTS = "评测结果"
KIND_DETAIL_SUFFIX = "结果明细"


def perspective_cn(perspective: str) -> str:
    """``P1/P2`` -> ``审阅一/审阅二``；未知值原样返回，不抛。"""
    return PERSPECTIVE_CN.get(str(perspective).upper(), str(perspective))


def report_stem(label: str, batch_id: str = "") -> str:
    """``Agent_Harness横评_<题集标签>_<批次>``。空段自动跳过。"""
    parts = [REPORT_STEM_PREFIX, str(label or "").strip("- _")]
    if batch_id:
        parts.append(str(batch_id).strip())
    return "_".join(part for part in parts if part)


def report_name(label: str, batch_id: str, kind: str, ext: str) -> str:
    """完整文件名：``…横评_<标签>_<批次>（<用途>）<扩展名>``。"""
    suffix = ext if ext.startswith(".") else f".{ext}"
    return f"{report_stem(label, batch_id)}（{kind}）{suffix}"


def detail_name(label: str, batch_id: str, perspective: str) -> str:
    """一份「审阅X结果明细」工作簿的文件名。"""
    return report_name(label, batch_id,
                       f"{perspective_cn(perspective)}{KIND_DETAIL_SUFFIX}", ".xlsx")


def results_name(label: str, batch_id: str, ext: str = ".xlsx") -> str:
    """正常流程的**单份**工作簿文件名：``…（评测结果）.xlsx``。

    不再按视角拆成「（审阅一结果明细）」「（审阅二结果明细）」两份：这一份里 P0/P1/P2
    全都有——随视角变化的页按「视角」列堆三块，其余页只发一次。
    """
    return report_name(label, batch_id, KIND_RESULTS, ext)


def is_harness_report(path) -> bool:
    """这份文件是本仓产出的交付物吗（用来把人工输入件与自家产物分开）。"""
    return str(getattr(path, "name", path)).startswith(REPORT_STEM_PREFIX)
