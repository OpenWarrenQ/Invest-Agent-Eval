"""Invest-Agent-Eval: full-chain evaluation for comparing AI agents and runtimes.

Pipeline: test set workbook -> synchronized batch runs -> normalized runlogs ->
deterministic validators + LLM judges -> Layer 2 process quality and Layer 3
admission/validity gates -> dimension scores -> anonymous comparison -> Excel
and HTML reports.

The package is grouped by pipeline stage; see :data:`MODULE_GROUPS` at the
bottom of this file for the machine-readable map. ``pipeline`` is the only
module left at package level because it is the orchestrator that spans every
group:

``core``     paths, contracts, configuration, LLM client, audit log, cost
``ingest``   test set parsing, asset import, rubric compilation, runlog
``gold``     dynamic and independent Gold, field-level comparison, references
``layer1``   judges, deterministic validators, metrics, blind comparison
``layer2``   process contract, process quality, failure profile
``layer3``   admission, validity, human adjudication
``scoring``  composition, weights, HardGate, perspectives
``report``   Excel, HTML, three-view and manual-correction reports

Legacy flat import paths (``eval_suite/<module>.py``) remain available as
compatibility shims; new code should import the grouped paths directly.
"""

from __future__ import annotations

import importlib

#: 机器可读的模块地图：子包 -> 该子包里的模块（按流水线顺序）。
#: ``pipeline`` 是唯一留在包顶层的模块——它是横跨全部子包的编排器。
#: 旧扁平路径（``eval_suite/<module>.py``）保留为兼容垫片，见那里的说明。
MODULE_GROUPS: dict[str, list[str]] = {
    "core": [
        "config", "layers", "llm", "audit_log", "usage_cost", "scoring_inputs",
        "deliverables",
    ],
    "ingest": ["testset", "assets", "compile_rubrics", "runlog"],
    "gold": [
        "dynamic_gold", "rebuild_gold", "gold_adapter", "correctness_assertions",
        "reference_answers", "static_gold",
    ],
    "layer1": [
        "judge", "validators", "metrics", "requirements", "comparison", "listwise",
        "consistency",
    ],
    "layer2": [
        "process_contract", "process_quality", "failure_profile", "layer2_report",
    ],
    "layer3": ["admission", "validity", "adjudication"],
    "scoring": ["scoring", "results"],
    "report": [
        "report_excel", "report_html", "three_views", "report_three_views",
        "manual_fixes",
    ],
}

#: 旧扁平导入路径 -> 新路径。仓库外的历史脚本仍按旧路径导入（如运行根目录下的
#: ``run_round2_batch.py``），这些名字因此必须以 ``eval_suite.<name>`` 保持可导入。
LEGACY_ALIASES: dict[str, str] = {
    "config": "core.config",
    "metrics": "layer1.metrics",
    "runlog": "ingest.runlog",
    "testset": "ingest.testset",
}


def _legacy_target(name: str) -> str | None:
    """旧扁平模块名 -> 新点分路径；不是已知模块名时返回 ``None``。"""
    for group, modules in MODULE_GROUPS.items():
        if name in modules:
            return f"{__name__}.{group}.{name}"
    return None


def __getattr__(name: str):
    """兼容钩子：旧的扁平属性访问 ``from eval_suite import judge`` 仍可用。

    模块已被分到各子包（见 :data:`MODULE_GROUPS`），但仓库外的历史脚本是按旧扁平
    路径写的。这里只为它们兜底，不做缓存以外的任何事；**新代码请直接 import 新
    路径**。点分形式 ``from eval_suite.judge import ...`` 由 :data:`LEGACY_ALIASES`
    对应的垫片模块兜底（两者覆盖的形态不同，缺一不可）。
    """
    target = _legacy_target(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return importlib.import_module(target)
