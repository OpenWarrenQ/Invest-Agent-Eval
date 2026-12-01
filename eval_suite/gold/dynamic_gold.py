"""把本批显式指定的 Gold 生成者（``--gold-harness``）的回答转成**动态 Gold**。

## 它补的是哪一段

``rebuild_gold`` 那条路是「独立取数」：Gold 由取数脚本按当批基准日自己打聚源
MCP 重拓，与被测答案同源不同路，证据强度最高。但它是一道**外加的步骤**——
要在跑批之外单独跑，漏跑就什么都没有。而冻结 Gold 的 ``as_of`` 停在
2026-09-15，对 10 月的批不适用，``gold_adapter._time_confounded`` 会直接把它
退回 ``unknown``：于是 ``correctness``（12 题里权重最重的一维，25–40）整批不可
评分，正式总分只剩过程与交付质量——答得对不对根本没进分。

本模块把 Gold 的**生成**并进跑批本身：Gold 生成者作为额外的 runner，与被测平台
**同一道题、同一瞬间**作答（见 ``config.GOLD_HARNESS``）；跑完之后把它的回答落成
``03_compiled_assets/dynamic_gold/<task_id>.json``，``gold_adapter`` 再用同一套
「反向核对」口径去核三个被测平台的数值主张。

## 必须说清楚的三件事（都落进产物字段，不靠文档承担）

1. **它不是独立信源**。``rebuild_gold`` 打的是 MCP，Claude 打的是它自己的知识与
   工具。所以产物写 ``source = "claude_dynamic_gold"``，与 ``gold_override``
   **分目录、分字段**；谁优先由 ``--gold-source`` 决定，默认**独立重拓的 Gold
   优先**。把两者混成一个「Gold」，报告就再也答不出「这条判据是哪来的」。
2. **它是「另一个 Agent 的独立作答」，不是标准答案**。反向核对只问一句：被测
   答案里的数值主张，在这份 Gold 里找不找得到。找不到 → 可疑；找得到 **不证明
   对**（两边同错时照样命中）。正确性的证据句会原样写明来源与来源模型。
3. **Gold 越长越宽**。反向核对是子串命中，Claude 的答案通常比被测方的答案长，
   可核面就大，命中率会**偏高**。这是这套做法天生的偏松方向，报告限制章节逐条
   写明，不当它没有。

## 判据（刻意的克制）

- 只取**自称跑成**的格子：状态落进「失败/超时/无进展」的题不生成 Gold，那题的
  正确性退回 ``unknown``。拿一段被截断的回答当标准答案，等于用故障冒充标准答案。
- 只做**原样切分**：回答按空行切段（没有空行就逐行切）存进 ``points``，不摘要、
  不改写、不判「哪些数才算重点」——最后那一步是猜，而猜错的方向恰好是「把被测方
  答对的数从 Gold 里抹掉」。原文另存 ``answer`` 一份，供人逐字复核。
- 正文**直接取 Gold 生成者的原始事件流**（``<harness>_runs/qNN.jsonl``，与 runner
  的 ``classify_items`` 同一口径），不读轨迹工作簿的「最终输出」列：那一列尾部
  被追加了 ``【产物文件】`` 清单，是 Excel 索引，不是答复正文。事件流不可读时
  才回退工作簿，并把 ``answer_source`` 记进产物。
- 短于 ``MIN_GOLD_CHARS`` 的回答不生成 Gold。这与 ``pipeline._cell_health`` 的
  可评门槛同值：两处口径必须一致，否则同一格会一边算「有可评内容」、
  一边算「没有 Gold」。

## 产物与用法

``<run_dir>/03_compiled_assets/dynamic_gold/<task_id>.json`` —— **不改冻结包**，与
``gold_override`` 同一条纪律。管线在 ``pipeline.evaluate`` 里自动生成并加载；
单独重跑用：

    python -m eval_suite.gold.dynamic_gold --run-dir eval_out/<ts>
"""
from __future__ import annotations

import argparse
import importlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

from eval_suite.core import config
from eval_suite.gold import rebuild_gold as _retrieval
from eval_suite.layer1.metrics import status_is_ok
from eval_suite.ingest import artifacts as _artifacts
# ``strip_artifact_block``：轨迹工作簿的「最终输出」列会在正文末尾追加一段
# ``【产物文件】`` 清单（runner 的 ``build_row`` 干的）。那是给 Excel 读者看的
# 索引，不是 Gold 生成者的答复正文；送进 Judge 前必须剥掉，否则绝对路径会混进
# 对照文本。实现放在 ``runlog``——它是按这一列建的那一层，补跑判据与评分包
# 都要用同一把尺子，口径只能有一处。
from eval_suite.ingest.runlog import (final_reply_from_events, find_trace_workbooks,
                                      match_questions, read_trace_workbook,
                                      strip_artifact_block)

#: 产物里的来源串。报告与适配器都按它区分「独立取数」与「另一个 Agent 的作答」，
#: 所以取一个与 ``gold_override`` 一眼能分开的名字。这个串是历史名（最初只有
#: Claude 当 Gold 生成者），为兼容旧批次保留；实际由哪家生成看 ``gold_harness``。
SOURCE_NAME = "claude_dynamic_gold"

#: 短于这个字符数的回答不算 Gold。与 ``pipeline.MIN_SUBSTANTIVE_CHARS`` 同值。
MIN_GOLD_CHARS = 200

#: 状态里出现这些字样就是「没跑成」，不生成 Gold。与 ``pipeline._BAD_STATUS_TOKENS``
#: 同一份口径——那里写死了字面量，这里不能再 import 一次（``pipeline`` 反过来要
#: import 本模块，会成环），所以两处改动必须一起改，注释互为指针。
_BAD_STATUS_TOKENS = ("失败", "超时", "异常", "未完成", "挂起", "无进展",
                      "fail", "error", "timeout")

#: record 里那条「这条 Gold 是什么」的固定说明。写进文件而不是留在代码里：
#: 半年后翻到这份 JSON 的人只会看到它，不会看到这个模块。
NOTE = (
    "本条 Gold 来自本批的 Gold 生成者（{harness}）对同一道题的独立作答，"
    "不是独立取数结果；核验方式为反向核对（被测答案里的数值主张能否在此文本中找到），"
    "命中不构成「正确」的证明，未命中才构成可疑。"
)


def directory(run_dir: Any) -> Path:
    """本批动态 Gold 的落盘目录（``<run_dir>/03_compiled_assets/dynamic_gold``）。"""
    return Path(run_dir) / "03_compiled_assets" / config.DYNAMIC_GOLD_DIR


def _points(answer: str) -> list[str]:
    """把回答原样切成可逐条引用的要点。**不摘要、不改写、不筛选**。"""
    text = (answer or "").strip()
    if not text:
        return []
    blocks = [b.strip() for b in re.split(r"\n[ \t]*\n", text) if b.strip()]
    if len(blocks) <= 1:
        blocks = [line.strip() for line in text.splitlines() if line.strip()]
    return blocks or [text]


def _same_period(as_of: str, expected: str) -> bool:
    """两份作答是不是同一期产的。任一侧取不到日期就不拦。

    为什么只比日期不比时刻：这批判据要防的是「拿昨天的行情判今天的答案」——
    市场数据按交易日变，跨一天必错；同一天之内的几十分钟差只是正常调度差。

    唯一例外是跨零点：Gold 生成者 10-28 09:12 才结束时，它看到的仍是 10-27
    收盘；被测平台 10-27 19:00 结束时看的是同一份行情。只放行**次日 09:30
    开盘前**，开盘后就是新行情了。

    为什么取不到日期时不拦：那时无法证明不同期，而拦下来等于让 Gold 静默消失。
    宁可放行并让 ``as_of`` 空着被人看见，也不要把「读不出」伪装成「不同期」。
    """
    left, right = str(as_of or ""), str(expected or "")
    if not (left and right):
        return True
    if left[:10] == right[:10]:
        return True
    left_date = re.search(r"(20\d{2})-(\d{2})-(\d{2})", left)
    right_date = re.search(r"(20\d{2})-(\d{2})-(\d{2})", right)
    if not (left_date and right_date):
        return False
    from datetime import date as _date

    span = (_date(*map(int, left_date.groups()))
            - _date(*map(int, right_date.groups()))).days
    if abs(span) != 1:
        return False
    # 哪一侧跨到次日都行；只要**较晚那一侧**在 09:30 开盘前，看到的就还是
    # 同一交易日收盘。
    later = left if span == 1 else right
    clock = re.search(r"[T ](\d{2}):(\d{2})", later)
    return bool(clock) and (int(clock.group(1)), int(clock.group(2))) < (9, 30)


def _base_date(layout: Any, fallback: str = "") -> str:
    """本批基准日：先问批次记录，取不到再退回这一行的结束时间。

    ``rebuild_gold.base_date_of`` 取不到时会 ``SystemExit``——那是它作为独立脚本
    该有的行为。这里不行：Gold 生成是评测链路里的一步，取不到日期只该让 Gold 缺
    ``base_date``（下游照样能核，只是证据句少了时点），不该把整批评测打死。
    """
    try:
        stamp = _retrieval.base_date_of(Path(layout.root))
    except SystemExit:
        stamp = ""
    return stamp or (fallback[:10] if fallback else "")


def _clear_own(out_dir: Path) -> int:
    """删掉本模块自己写的那些记录，让目录**镜像这一次的结论**。返回删了几份。

    为什么必须先清：``load`` 的规则是「读目录里所有 source 对得上的文件」，而同期闸
    会把上一次留下的记录一直放在盘上——重跑一次，被闸拦下的那些文件还在，于是
    「这一次没有 Gold」的结论被上一次的产物悄悄推翻，而两边都不报错。

    只删 ``source`` 是我们自己的文件：人手放进来的东西不动（``load`` 本来也不认它）。
    """
    removed = 0
    if not out_dir.is_dir():
        return 0
    for path in sorted(out_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError, TypeError):
            continue
        if isinstance(data, dict) and str(data.get("source") or "") == SOURCE_NAME:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def frozen_test_sets(layout: Any) -> list[Path]:
    """本批**冻结**的那几份题集（按 ``testset_manifest.json`` 的顺序）。

    为什么必须走它、而不是 ``config`` 的默认题集：这个 CLI 的 ``--run-dir`` 是唯一
    入口，却曾漏了跟着批次走题集。默认题集（配置里那本 Smoke12）与批次实际跑的那几本
    一旦不同，命令就会拿**另一本书**的题号去匹配轨迹——86 题的批次只生成 12 份 Gold，
    还会顺手把上一版正确的 Gold 删掉（见 :func:`_remove_stale`）。这类错在产物里
    看不出来：文件在、要点也在，只是题号对错了书。

    清单里存的是**文件名**（多份题集合并时按顺序落 ``files``，见
    ``pipeline.freeze_batch_inputs``），所以这里按 ``01_traces`` 拼回绝对路径。
    清单与文件都不在时返回空表，调用方退回 ``load_questions()`` 的默认口径。
    """
    # 只在函数里 import：``pipeline`` 反过来要 import 本模块，放到模块顶层会成环
    # （与 ``main`` 里那两行同一个理由）。
    from eval_suite.pipeline import TEST_SET_MANIFEST  # noqa: PLC0415

    for manifest in (Path(getattr(layout, "traces", "")) / TEST_SET_MANIFEST,
                     Path(getattr(layout, "root", "")) / TEST_SET_MANIFEST):
        if not manifest.is_file():
            continue
        try:
            files = json.loads(manifest.read_text(encoding="utf-8")).get("files") or []
        except (OSError, ValueError, AttributeError):
            continue
        base = manifest.parent
        rows = [base / str(name) for name in files if str(name).strip()]
        rows = [path for path in rows if path.is_file()]
        if rows:
            return rows
    return []


def build(
    layout: Any, questions: Sequence[Any], *, harness: str | None = None,
    reference_dates: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """读 Gold 生成者的轨迹工作簿，逐题落盘一条动态 Gold。返回元信息。

    返回的 ``records`` 是**写盘后回读**的那一份（``load``），不是内存里的草稿：
    与 ``compile_assets`` → ``load_override`` 同一条纪律——磁盘上的文件才是权威，
    内存里再拼一份只是多一处能漂移的地方。

    ``reference_dates`` 是 ``{task_id: 该题被测平台的作答日期}``（``YYYY-MM-DD``）。
    给了就过**同期闸**：Gold 生成者的作答日期与它不一致的题不生成 Gold。理由与
    ``gold_adapter._time_confounded`` 一字不差——不同期的市场数据必然对不上，
    拿它出分会把三家的正确性一起判错，而从输出上看不出来。单独跑 CLI 时没有参照物，
    不传即不判，``as_of`` 照实记下供人事后核。
    """
    harness = str(harness or config.GOLD_HARNESS).strip()
    meta: dict[str, Any] = {
        "source": SOURCE_NAME,
        "harness": harness,
        "available": False,
        "written": [],
        "missing": {},
        "records": {},
        "period_checked": 0,
        # 答复正文从哪来：优先原始事件流，读不出才回退轨迹工作簿。
        "answer_sources": {"events": 0, "trace_workbook": 0},
        # 有多少条 Gold 带上了可读的交付物正文（二进制只登记不计）。
        "artifacts_inlined": 0,
    }
    workbook = find_trace_workbooks(layout.traces).get(harness)
    out_dir = directory(layout.root)
    # 无论这一次能不能产出，都先把上一次的记录清掉：目录要**镜像这一次的结论**
    # （理由见 ``_clear_own``）。清了之后这一批的 Gold 要么是本次现算的，要么
    # 一份都没有——不会剩下一次的半截产物。
    meta["cleared"] = _clear_own(out_dir)
    if workbook is None:
        meta["reason"] = f"未找到 {harness} 的轨迹工作簿（{layout.traces}）"
        return meta
    try:
        trace = read_trace_workbook(workbook, harness)
    except Exception as exc:  # 读不出不阻断评测，如实记原因
        meta["reason"] = f"{workbook.name} 读不出：{exc}"
        return meta

    matched = match_questions(trace.rows, list(questions))
    rows = {row.index: row for row in trace.rows}
    # Gold 生成者的交付物目录（runner 的 ``--artifact-dir``）。它跟轨迹工作簿上的
    # 「产物文件」清单合起来才是一份完整作答：清单说「交了哪些文件」，这里读出
    # 「文件里是什么」。只登记不读内容，Judge 就只能看到文件名。
    artifact_dir = Path(layout.artifacts) / harness
    for index, question in sorted(matched.items()):
        row = rows.get(index)
        if row is None:
            continue
        task_id = str(getattr(question, "task_id", "") or "")
        if not task_id:
            continue
        status = (row.status or "").strip()
        # 优先读 Gold 生成者自己的原始事件流。轨迹工作簿的「最终输出」列尾部
        # 还挂着 `【产物文件】` 清单（runner 为了 Excel 读者追加的），既不是
        # 答复正文，也会把绝对路径带进 Judge 的对照文本。
        events_file = str(getattr(row, "events_file", "") or "").strip()
        answer = final_reply_from_events(harness, events_file)
        answer_source = "events" if answer else ""
        if not answer:
            answer = strip_artifact_block(row.final_output or "")
            answer_source = "trace_workbook" if answer else ""
        if status and (any(t in status.lower() for t in _BAD_STATUS_TOKENS)
                       or not status_is_ok(status)):
            meta["missing"][task_id] = f"Gold 生成者状态「{status}」，不生成 Gold"
            continue
        if len(answer) < MIN_GOLD_CHARS:
            meta["missing"][task_id] = (
                f"Gold 生成者最终输出仅 {len(answer)} 字（<{MIN_GOLD_CHARS}），"
                "不到可评门槛"
            )
            continue
        stamp = str(row.ended_at or "")
        expect = str((reference_dates or {}).get(task_id) or "")
        if expect and stamp:
            meta["period_checked"] += 1
        if not _same_period(stamp, expect):
            meta["missing"][task_id] = (
                f"Gold 生成者的作答日期 {stamp[:10]} 与本批被测平台的 {expect[:10]} 不同期，"
                "不生成 Gold（不同期的行情必然对不上，拿它出分等于把三家一起判错）"
            )
            continue
        artifact_entries = _artifacts.collect(row.artifacts, base_dir=artifact_dir)
        if any(str(entry.get("text") or "").strip() for entry in artifact_entries):
            meta["artifacts_inlined"] += 1
        record = {
            "task_id": task_id,
            "source": SOURCE_NAME,
            "status": status or "无状态标注",
            "gold_harness": harness,
            "gold_model": (row.model or "").strip(),
            "gold_thread_id": (row.thread_id or "").strip(),
            "as_of": row.ended_at or "",
            "base_date": _base_date(layout, row.ended_at or ""),
            "characters": len(answer),
            "question": row.question or "",
            "points": _points(answer),
            "answer": answer,
            # 审计：这份 Gold 的正文是从哪一份原料取的。截断/回退必须能看见。
            "answer_source": answer_source,
            "events_file": events_file,
            "artifact_paths": list(row.artifacts),
            # 交付物正文。Judge 的参考材料会一并带上（``judge._reference_material``）：
            # 交付物是「交付物质量」这条维度的评分对象，只有文件名等于没给。
            # 抽取有上限、只抽文本与表格，边界见 ``ingest.artifacts`` 模块头。
            "artifacts": artifact_entries,
            # 反向核对只用得到 ``points`` / ``base_date``；其余字段是**审计用**的
            # 来源标记——留下它们，报告才答得出「这条 Gold 是哪一次运行、哪个模型
            # 的哪一份回答」。
            "note": NOTE.format(harness=harness),
        }
        if answer_source:
            meta["answer_sources"][answer_source] += 1
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"{task_id}.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        meta["written"].append(task_id)

    meta["available"] = bool(meta["written"])
    meta["workbook"] = workbook.name
    meta["model"] = next(
        (r.model for r in trace.rows if (r.model or "").strip()), ""
    )
    meta["records"] = load(layout.root)
    # 基准日按**写盘回读**的那一份取，保证报告里印的就是文件里的值。
    meta["base_date"] = next(
        (str(record.get("base_date") or "") for record in meta["records"].values()
         if record.get("base_date")),
        "",
    )
    return meta


def load(run_dir: Any) -> dict[str, dict[str, Any]]:
    """从 ``<run_dir>/03_compiled_assets/dynamic_gold/*.json`` 读回本批的动态 Gold。

    只收 ``source`` 对得上的那几份——目录里万一混进一份别的来源（人手放进去的、
    旧版本留下的），宁可当没有，也不要让一份来路不明的文本被当成 Gold 用来打分。
    """
    root = directory(run_dir)
    out: dict[str, dict[str, Any]] = {}
    if not root.is_dir():
        return out
    for path in sorted(root.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        if str(data.get("source") or "") != SOURCE_NAME:
            continue
        task_id = str(data.get("task_id") or path.stem)
        if data.get('points') or str(data.get('answer') or '').strip():
            out[task_id] = data
    return out


def selftest() -> list[str]:
    """离线自检：口径是否还与上游一致。返回问题列表（空 = 通过）。"""
    problems: list[str] = []
    if _points("") != []:
        problems.append("空回答应切出 0 条要点")
    if _points("a\n\nb") != ["a", "b"]:
        problems.append("按空行切段的规则变了")
    if _points("a\nb") != ["a", "b"]:
        problems.append("没有空行时应退回逐行切")
    if strip_artifact_block("正文\n\n【产物文件】\n- a.xlsx\n- b.py") != "正文":
        problems.append("轨迹工作簿追加的产物清单没有被剥掉")
    if strip_artifact_block("正文里提到【产物文件】但不在尾部") != "正文里提到【产物文件】但不在尾部":
        problems.append("产物清单的剥离规则误伤了正文")
    if SOURCE_NAME == "gold_override":
        problems.append("动态 Gold 的来源串与独立重拓 Gold 撞名了")
    if not _same_period("2026-10-16 09:00:00", "2026-10-16 17:00:00"):
        problems.append("同一天的两份作答被同期闸拦下了（应当放行）")
    # 跨零点的例外只放到**次日 09:30 开盘前**（见 ``_same_period``）：09:00 仍在
    # 同一交易日收盘上，10:00 已经是新行情了。原先这里拿 09:00 当"应当拦"，
    # 与文档写的例外规则正好相反，于是这条自检每次跑都报未通过。
    if not _same_period("2026-10-17 09:00:00", "2026-10-16 17:00:00"):
        problems.append("跨零点到次日开盘前的作答被同期闸拦下了（应当放行）")
    if _same_period("2026-10-17 10:00:00", "2026-10-16 17:00:00"):
        problems.append("次日开盘后的作答没被同期闸拦下（应当拦）")
    if _same_period("2026-10-18 09:00:00", "2026-10-16 17:00:00"):
        problems.append("相差两天的作答没被同期闸拦下（应当拦）")
    if not _same_period("", "2026-10-16"):
        problems.append("取不到日期时应当放行而不是拦下")
    if config.GOLD_ENABLED:
        if config.GOLD_HARNESS in config.HARNESSES:
            problems.append("Gold 生成者出现在被评测平台列表里（HARNESSES）")
        if config.GOLD_HARNESS not in config.BATCH_HARNESSES:
            problems.append("Gold 生成者不在跑批派发列表里（BATCH_HARNESSES）")
    elif config.GOLD_HARNESS in config.BATCH_HARNESSES:
        problems.append("动态 Gold 未启用，Gold 生成者却仍进了跑批派发列表")
    if not config.model_pin_for(config.GOLD_HARNESS) == config.GOLD_MODEL_PIN:
        problems.append("Gold 生成者的钉模型读不出来")
    for harness in config.HARNESSES:
        if config.model_pin_for(harness) != config.HARNESS_MODEL_PIN.get(harness, ""):
            problems.append(f"被测平台 {harness} 的钉模型被 MODEL_PINS 改动了")
    return problems


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    parser = argparse.ArgumentParser(
        description="把本批 Gold 生成者的回答落成本批的动态 Gold"
    )
    parser.add_argument("--run-dir", required=True, help="批次目录")
    parser.add_argument(
        "--gold-harness", default="",
        choices=list(dict.fromkeys(["Claude", *config.SELECTABLE_HARNESSES])),
        help="用哪一家的轨迹生成 Gold（默认取 config.GOLD_HARNESS）")
    parser.add_argument("--json", action="store_true", help="只输出 JSON 元信息")
    args = parser.parse_args(argv)

    if args.gold_harness:
        config.set_gold_harness(args.gold_harness)

    # 只在 CLI 里 import：``pipeline`` 反过来要 import 本模块，放到模块顶层会成环。
    from eval_suite.pipeline import Layout  # noqa: PLC0415
    from eval_suite.ingest.testset import load_questions  # noqa: PLC0415

    root = Path(args.run_dir)
    if not root.is_dir():
        raise SystemExit(f"--run-dir 不存在：{root}")
    layout = Layout(root=root, batch_id=root.name)
    # 题集跟批次走，不跟配置默认走：默认题集与本批跑过的那几本不同时，按错书匹配
    # 轨迹会把 Gold 生成到别的题号上（见 :func:`frozen_test_sets`）。
    questions = load_questions(frozen_test_sets(layout) or None)
    meta = build(layout, questions, harness=config.GOLD_HARNESS)
    if args.json:
        print(json.dumps(meta, ensure_ascii=False, indent=2, default=str))
        return 0
    print(f"=== 动态 Gold（来源：{meta['harness']}）===")
    print(f"  批次：{root}")
    if not meta["available"]:
        print(f"  ✗ 未生成：{meta.get('reason') or '轨迹里没有可用的回答'}")
        return 1
    print(f"  轨迹：{meta.get('workbook')}，来源模型：{meta.get('model') or '未标注'}")
    sources = meta.get("answer_sources") or {}
    if sources:
        print(
            f"  正文来源：原始事件流 {sources.get('events', 0)} 题"
            + (f"，轨迹工作簿回退 {sources['trace_workbook']} 题"
               if sources.get("trace_workbook") else "")
        )
    print(f"  题集：{len(questions)} 题（{len(frozen_test_sets(layout))} 份冻结题集）")
    print(f"  生成 {len(meta['written'])} 份 -> {directory(root)}")
    for task_id in meta["written"]:
        points = len((meta["records"].get(task_id) or {}).get("points") or [])
        print(f"    {task_id:<10} 要点 {points} 条")
    for task_id, why in sorted(meta["missing"].items()):
        print(f"    {task_id:<10} ✗ {why}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
