"""Build the self-contained Quickstart 3-question example.

The example is a *subset* of a larger Smoke12 scoring-asset pack:

* the human-readable workbook keeps only the first three task cards;
* the frozen asset root keeps only the files the evaluator actually reads;
* every path is supplied on the command line, so this tool never embeds a
  machine-specific absolute path.

Typical use::

    python examples/build_quickstart_assets.py \
        --source-workbook path/to/Smoke12.xlsx \
        --source-assets path/to/01_FROZEN_ASSET \
        --out examples/quickstart
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
from datetime import date
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

OVERVIEW_RE = re.compile(r"^\d+_.*资产总览$")
RULES_RE = re.compile(r"^\d+_.*通用评分.*守门规则$")
TECH_RE = re.compile(r"^\d+_.*技术指标$")
CARD_RE = re.compile(r"^Q(?P<seq>\d+)_(?P<task_id>.+)$")

TASK_FILES = (
    "task.json",
    "judge_rubric.json",
    "validators.json",
    "hardgates.json",
    "gold_contract.json",
    "gold_snapshot.json",
    "gold_calibration_rc6.json",
)


def _first_sheet(names: list[str], pattern: re.Pattern[str]) -> str:
    for name in names:
        if pattern.match(name):
            return name
    raise SystemExit(f"找不到匹配 {pattern.pattern!r} 的工作表：{names}")


def _header_row(rows: list[list[Any]]) -> tuple[int, int]:
    for index, row in enumerate(rows):
        for column, value in enumerate(row):
            if str(value or "").strip() in {"任务ID", "题号"}:
                return index, column
    raise SystemExit("总览页找不到「任务ID / 题号」表头")


def _task_rows(worksheet) -> tuple[int, int, list[tuple[int, str]]]:
    rows = [list(row) for row in worksheet.iter_rows(values_only=True)]
    header_index, id_column = _header_row(rows)
    found: list[tuple[int, str]] = []
    for index in range(header_index + 1, len(rows)):
        value = str(rows[index][id_column] or "").strip() if id_column < len(rows[index]) else ""
        if value and value not in {"任务ID", "题号"}:
            found.append((index + 1, value))
    return header_index + 1, id_column + 1, found


def _keep_first_tasks(worksheet, keep: list[str]) -> None:
    """Delete task rows outside ``keep`` while leaving trailing notes intact."""
    _, _, found = _task_rows(worksheet)
    doomed = [row for row, task_id in found if task_id not in keep]
    for row in reversed(doomed):
        worksheet.delete_rows(row, 1)


def _trim_contract(contract_path: Path, keep: list[str]) -> None:
    payload = json.loads(contract_path.read_text(encoding="utf-8-sig"))
    specs = payload.get("task_specs")
    if isinstance(specs, dict):
        payload["task_specs"] = {task_id: specs[task_id] for task_id in keep if task_id in specs}
    payload["quickstart_subset"] = True
    contract_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def build_workbook(source: Path, out: Path, keep: list[str]) -> None:
    workbook = load_workbook(source)
    names = list(workbook.sheetnames)
    overview = _first_sheet(names, OVERVIEW_RE)
    rules = _first_sheet(names, RULES_RE)
    tech = _first_sheet(names, TECH_RE)

    cards = {
        match.group("task_id"): name
        for name in names
        if (match := CARD_RE.match(name))
    }
    missing = [task_id for task_id in keep if task_id not in cards]
    if missing:
        raise SystemExit(f"题集里缺少题卡：{missing}")

    _keep_first_tasks(workbook[overview], keep)
    _keep_first_tasks(workbook[tech], keep)

    for name in names:
        if name in {overview, rules, tech}:
            continue
        if CARD_RE.match(name) and name in {cards[task_id] for task_id in keep}:
            continue
        del workbook[name]

    for task_id, sheet in cards.items():
        if task_id in keep:
            workbook[sheet].sheet_state = "visible"

    workbook[overview].title = "01_3题资产总览"
    workbook[tech].title = "03_3题技术指标"
    workbook["01_3题资产总览"]["A1"] = "Quickstart｜3题资产总览（示例）"
    workbook["03_3题技术指标"]["A1"] = "Quickstart｜3题技术指标（示例）"
    if "00_阅读说明" in workbook.sheetnames:
        notes = workbook["00_阅读说明"]
        notes["A1"] = "Quickstart｜3题评分资产（示例）"
        notes["A3"] = "仓内示例只含 LEG-017、LEG-019、LEG-027 三题；使用自己的题集时按相同表结构替换。"
    workbook.save(out)


def build_assets(source: Path, out: Path, keep: list[str]) -> None:
    config_dir = out / "config"
    assets_dir = out / "assets"
    runtime_dir = out / "runtime"
    config_dir.mkdir(parents=True, exist_ok=True)
    assets_dir.mkdir(parents=True, exist_ok=True)
    runtime_dir.mkdir(parents=True, exist_ok=True)

    for item in (source / "config").glob("*.json"):
        shutil.copy2(item, config_dir / item.name)
    for item in (source / "config").glob("*.md"):
        # The upstream note describes the full 12-task pack; the Quickstart
        # README is the relevant one here.
        continue

    contract = next(config_dir.glob("validator-judge-contract*.json"), None)
    if contract is None:
        raise SystemExit("评分资产 config/ 下缺少 validator-judge-contract*.json")
    _trim_contract(contract, keep)

    engine = source / "runtime" / "smoke12_validator_engine.py"
    if not engine.is_file():
        raise SystemExit(f"评分资产缺少校验引擎：{engine}")
    shutil.copy2(engine, runtime_dir / engine.name)

    for task_id in keep:
        src = source / "assets" / task_id
        if not src.is_dir():
            raise SystemExit(f"评分资产缺少题目目录：{src}")
        dst = assets_dir / task_id
        dst.mkdir(parents=True, exist_ok=True)
        for name in TASK_FILES:
            item = src / name
            if item.is_file():
                shutil.copy2(item, dst / name)
        missing = [name for name in TASK_FILES if not (dst / name).is_file()]
        if missing:
            raise SystemExit(f"{task_id} 缺少必需文件：{missing}")

    manifest = {
        "kind": "quickstart-subset",
        "generated_on": date.today().isoformat(),
        "tasks": keep,
        "note": "示例数据由完整评分资产包裁剪；只保留评测引擎实际读取的逐题文件。",
    }
    (out / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-workbook", required=True, type=Path)
    parser.add_argument("--source-assets", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument(
        "--task", action="append", dest="tasks",
        help="要保留的 task_id，可重复；默认取总览页前三题",
    )
    args = parser.parse_args()

    source_workbook = args.source_workbook.resolve()
    source_assets = args.source_assets.resolve()
    out = args.out.resolve()
    if not source_workbook.is_file():
        raise SystemExit(f"题集不存在：{source_workbook}")
    if not source_assets.is_dir():
        raise SystemExit(f"评分资产不存在：{source_assets}")

    workbook = load_workbook(source_workbook, read_only=True)
    overview = _first_sheet(list(workbook.sheetnames), OVERVIEW_RE)
    _, _, found = _task_rows(workbook[overview])
    workbook.close()
    keep = args.tasks or [task_id for _, task_id in found[:3]]
    if len(keep) != 3:
        raise SystemExit(f"示例需要 3 道题，当前是 {keep}")

    testset_dir = out / "testset"
    assets_out = out / "scoring-assets" / "01_FROZEN_ASSET"
    testset_dir.mkdir(parents=True, exist_ok=True)
    build_workbook(source_workbook, testset_dir / "smoke3.xlsx", keep)
    build_assets(source_assets, assets_out, keep)
    print(f"workbook: {testset_dir / 'smoke3.xlsx'}")
    print(f"assets:   {assets_out}")
    print(f"tasks:    {', '.join(keep)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
