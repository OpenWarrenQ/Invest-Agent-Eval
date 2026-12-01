"""方案 §17 产出文件索引。

方案 §17 用**文档名**描述交付物（``Layer3A_评分准入报告``、``运行×维度证据就绪矩阵``…），
而实际落盘用的是 ``layer3a_report.json`` / ``layer3a_matrix.csv`` 这类工程名。两套名字
之间没有映射表时，"§17 要求的东西到底生成了没有"只能靠人记，换一版目录结构就会
答错。

本模块只做一件事：把 §17 的每一行翻成**本批次里的真实路径**，并标出是否生成。
它不读分数、不改任何结论，Excel 的 ``25_产出文件索引`` 与 HTML 的「方法与限制」
页共用同一份行，避免两版报告给出不同的交付物清单。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable, Sequence

from eval_suite.core.layout_names import LEGACY_DIR_NAMES

#: ``(§17 文件, 实际产物 glob, 用途, 必需性)``。glob 相对于批次根目录。
#: 一个条目可以对应多个文件；全部展开后合并成单元格里的换行清单。
_INDEX: tuple[tuple[str, tuple[str, ...], str, str], ...] = (
    ("批次总清单与版本Manifest",
     ("01_traces/batch_report.json",),
     "派发计划、各平台 runner 结果、补跑记录与批次时点", "必需"),
    ("测评集正式包",
     ("01_traces/query_*.xlsx", "03_compiled_assets/contract.json",
      "03_compiled_assets/bundle_index.json"),
     "题目、评分合同、逐题权重与所有权", "必需"),
    ("答案采集包_平台名",
     ("01_traces/*-trace.xlsx", "01_traces/*_runs",
      "04_runlogs/runlogs.jsonl"),
     "各平台原始 trace、附件与归一化 runlog", "必需"),
    ("Gold事实包",
     ("03_compiled_assets/asset_root/assets/*/gold_snapshot.json",
      "03_compiled_assets/asset_root/assets/*/gold_calibration_rc6.json",
      "03_compiled_assets/dynamic_gold"),
     "静态 Gold、校准 Gold 与 Claude 动态 Gold", "必需"),
    ("Layer3A_评分准入报告",
     ("05_evaluation/layer3a_report.json",
      "05_evaluation/layer3a_checks.jsonl"),
     "评分前五道准入门与逐条检查记录", "必需"),
    ("运行×维度证据就绪矩阵",
     ("05_evaluation/layer3a_matrix.csv",),
     "每条运行 × 每个维度的 READY/HOLD/BLOCKED 状态", "必需"),
    ("Layer1A_单答案绝对评分明细",
     ("05_evaluation/eval_results.json",),
     "逐维 Judge 输出、共识、Validator 映射与最终分", "必需"),
    ("Layer1B_多答案相对比较结果",
     ("05_evaluation/layer1b_comparison.json",
      "05_evaluation/layer1b_summary.json"),
     "三平台同题盲比较、名次组、并列与未决关系", "条件生成"),
    ("Layer1C_评分一致性检查",
     ("05_evaluation/layer1c_consistency.json",),
     "绝对分异常、复核建议与业务结论", "条件生成"),
    ("Layer2_过程质量评分明细",
     ("05_evaluation/layer2_process_quality.json",),
     "功能路径、失败恢复、执行效率与 Planning 诊断", "必需"),
    ("HardGate候选与裁决记录",
     ("05_evaluation/adjudications.json",
      "05_evaluation/eval_results.json"),
     "P0/P1 候选（06/07 表与 eval_results）与人工裁决记录（adjudications.json；"
     "未裁决时该文件不存在）", "必需"),
    ("Layer3B_评分可信性报告",
     ("05_evaluation/layer3b_report.json",
      "05_evaluation/layer3b_matrix.csv"),
     "八族检查、发布门禁与降级说明", "必需"),
    ("人工复核与版本化重算记录",
     ("05_evaluation/adjudications.json",
      "05_evaluation/rerun_index.json"),
     "裁决留痕与按新版本局部重算的记录", "条件生成"),
    ("正式评分数据集",
     ("05_evaluation/eval_results.json",
      "05_evaluation/platform_summary.json"),
     "报告唯一数据源（冻结后不再由报告阶段改写）", "必需"),
    ("正式评测报告",
     ("06_reports/*.xlsx", "06_reports/*.html"),
      "两套审阅视角工作簿与 HTML 报告", "必需"),
    ("证据与版本总索引",
     ("05_evaluation/layer3b_report.json",
      "06_reports/*.html"),
     "版本、哈希、证据引用与追溯入口（09_版本与审计表同源）", "必需"),
)


def _root_of(results: Any, report_dir: Path | None) -> Path:
    if report_dir is not None:
        return Path(report_dir).parent
    diagnostics = getattr(results, "diagnostics", {}) or {}
    return Path(str(diagnostics.get("输出目录") or ""))


#: 新目录名 -> 历史目录名。旧批次仍在原地续跑，导出清单时两套都要能扫到。
_REPORT_DIRS = ("06_reports", LEGACY_DIR_NAMES["06_reports"])


_LEGACY_DIRS = {
    f"{name}/": f"{legacy}/" for name, legacy in LEGACY_DIR_NAMES.items()
}


def _expand(root: Path, patterns: Sequence[str], prefix: str = "",
            batch: str = "") -> list[Path]:
    """按 glob 展开，并对 ``06_reports`` 只取本代报告。

    同一目录里常驻着上一代/换题集后的旧报告（文件名带批次号但**题集标签不同**）。
    不过滤的话，「正式评测报告」这一行会把旧文件一起列进来，读者无法判断哪份是
    本次的。

    本代判定要同时吃两代文件名规则（用户第 6 项把交付名改成
    ``Agent_Harness_Eval_<题集>_<批次>_<用途>``，题集标签不再落在开头）：

    * 新名：前缀与批次号**都在**名字里；
    * 旧名：``<题集>-…-<批次>.xlsx`` / ``<题集>-评测报告.html``，只有题集标签，
      报告 HTML 那一档连批次号都没有。

    所以判据是「题集标签在名字里」，批次号能对上时再收紧一层；旧名 HTML 那一档
    退回只按题集标签认，维持与升级前相同的可见性。
    """
    def _is_current(name: str) -> bool:
        if prefix not in name:
            return False
        return not batch or batch in name

    hits: list[Path] = []
    for pattern in patterns:
        variants = [pattern]
        for new_dir, old_dir in _LEGACY_DIRS.items():
            if pattern.startswith(new_dir):
                variants.append(old_dir + pattern[len(new_dir):])
        for variant in variants:
            for path in sorted(root.glob(variant)):
                if (prefix and any(part in path.parts for part in _REPORT_DIRS)
                        and not _is_current(path.name)):
                    continue
                if path not in hits:
                    hits.append(path)
    return hits


def index_rows(results: Any, report_dir: Path | None = None) -> list[dict[str, str]]:
    """§17 每一行 -> 本批次的真实路径与生成状态。"""
    root = _root_of(results, report_dir)
    diagnostics = getattr(results, "diagnostics", {}) or {}
    prefix = str(diagnostics.get("报告前缀") or diagnostics.get("测评集") or "")
    batch = str(getattr(results, "batch_id", "") or "")
    rows: list[dict[str, str]] = []
    for name, patterns, purpose, necessity in _INDEX:
        hits = (_expand(root, patterns, prefix, batch)
                if root and root.exists() else [])
        relative: list[str] = []
        for path in hits:
            try:
                relative.append(str(path.relative_to(root)))
            except ValueError:
                relative.append(str(path))
        if len(relative) > 6:
            # 逐题资产动辄几十个文件，全列会把单元格撑成一面墙；保留前 6 个 +
            # 总数，读者仍能按目录定位，报告也可读。
            shown = relative[:6]
            shown.append(f"…共 {len(relative)} 个")
            relative = shown
        if relative:
            status = "已生成"
        elif necessity == "条件生成":
            status = "未生成（本轮无该类内容）"
        else:
            status = "未生成"
        rows.append({
            "§17 文件": name,
            "实际产物": "\n".join(relative) if relative else "—",
            "用途": purpose,
            "必需性": necessity,
            "状态": status,
        })
    return rows


def missing_required(results: Any, report_dir: Path | None = None) -> list[str]:
    """未生成的**必需**交付物名称。供自检与报告页脚使用。"""
    return [row["§17 文件"] for row in index_rows(results, report_dir)
            if row["状态"] == "未生成"]
