"""End-to-end orchestration: batch -> traces -> compile -> evaluate -> report.

Stages are separable and each writes into ``eval_out/<timestamp>/``:

``batch``     runs the three harness runners as subprocesses and freezes the
              trace workbooks and artifacts they produce
``compile``   derives the per-question rubrics and the validator contract
``evaluate``  normalises traces into runlogs, runs the deterministic validators
              and the dual judges, and composes the scores
``report``    writes the Excel workbooks and the HTML report

``evaluate`` and ``report`` read only from the frozen directory, so a scoring
decision can be re-derived and audited without re-running a single model call.
Nothing in the evaluation stages mutates the batch output.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from eval_suite.core import config
from eval_suite.core.layout_names import batch_dir
from eval_suite.report import naming as NAMING
from eval_suite.report import task_exclusion as TASK_EXC
from eval_suite.core import audit_log as ALOG
from eval_suite.layer3 import adjudication as ADJ
from eval_suite.gold import dynamic_gold as DG
from eval_suite.gold import gold_adapter
from eval_suite.layer1 import listwise
from eval_suite.gold import reference_answers
from eval_suite.gold import static_gold
from eval_suite.layer2 import process_contract as PC
from eval_suite.ingest.assets import load_frozen
from eval_suite.ingest.compile_rubrics import TaskBundle, compile_all, write_bundles
from eval_suite.ingest import testset as TS
from eval_suite.layer1.judge import (
    JudgeCache,
    JudgeOutput,
    build_packet,
    compute_consensus,
    judge_once,
    merge_hardgate_candidates,
    resolve_bindings,
    system_prompt_hash,
)
from eval_suite.core.llm import LLMClient
from eval_suite.layer1.metrics import (
    RunMetrics,
    aggregate,
    metrics_from_runlog,
    status_is_config_fault,
    status_is_deferred,
    status_is_external_fault,
    status_is_ok,
    utilization,
)
from eval_suite.scoring.results import EvalResults, RunRecord, build_evidence
from eval_suite.ingest.runlog import (TraceRow, build_runlog, find_trace_workbooks, match_questions,
                                      read_trace_workbook, write_runlogs)
from eval_suite.scoring.scoring import (
    HardGateFinding,
    RunScore,
    apply_hardgate,
    build_dimension_scores,
    official_score_for,
    perspective_scores,
    weighted_score,
)
from eval_suite.ingest.testset import Question, load_questions, select_sample, write_query_workbook
from eval_suite.layer2 import failure_profile as FP
from eval_suite.layer1.validators import (describe_observation, register, seed_observations,
                                          set_bundles)
from eval_suite.layer3.validity import denominator_profile as _denominator_profile

#: Runner exit codes that mean the batch cannot be trusted at all.
_FATAL_EXIT = 2

#: 同步批里一道题的**统一作答窗口**（秒）。非零时，同一组的几个 runner 拿到的是
#: 「距离这个时刻还剩多久」当 ``--timeout``，于是它们在**同一个墙钟 instant 收口**。
#:
#: **2026-10-27 起默认 0 = 不启用**（值与 ``config.TRACE_TIMEOUT_SECONDS`` 同源）。
#: 这条路走了三步才归零，每一步都是实测逼出来的：
#:   1. 2400（40 分钟）：为了盖住 Claude q07 那道 2114.9 秒才成功交卷的格子。
#:   2. 900（15 分钟，2026-10-20 的用户决定）：靠同批引入的「超时可用即收口」
#:      （``_salvage_reason``）抵消——剪掉的是等待时间，不是答案。
#:   3. 0（现在）：因为「可用即收口」只救得了**产物已经够评分**的那些格子，
#:      而窗口本身两个方向都在犯错——
#:        - 误杀：历史批次里被 1200 秒剪掉的四格（q09 1200.9 秒已成稿 27 KB 在转
#:          docx、DSH q09 1201.6 秒 4 个子 Agent 未收口、Claude q08 1310.3 秒、
#:          Claude q09 1200.4 秒）事件流**一直在动**，是「还在干、时间不够」；
#:        - 漏杀：20261010 q03 那组 DSH 会话早已不出事件却仍在等，一个人白等到
#:          1800.2 秒；窗口拦不住它，只是把「白等」换成了「等到窗口用完」。
#:        - 外溢：剪掉一格会把同题**另外几家已经跑好的结果一起作废重发**
#:          （``repair_gaps`` 默认整题重发），所以每次误杀都是成倍浪费。
#:
#: 止血改由活性判据承担：``IDLE_STALL_SECONDS``（没动静才算失败）+
#: ``INFLIGHT_STALL_SECONDS``（在干活就让它跑完）。要复现旧口径传 ``--deadline 900``。
SYNC_DEADLINE_SECONDS = config.TRACE_TIMEOUT_SECONDS

#: 统一截止之外再给 runner 多少秒**收尾宽限**。各 runner 都自己按 ``--timeout``
#: 退出，但万一某家（或多轮澄清的那家）没把预算算对，整组就会一起卡在那道题上。
#: 超过这个宽限还没退出，管线直接按进程树杀掉并把这一格记成未收口——宁可留一格
#: 失败，也不要让一批里的一道题把后面 11 题全堵住。
DEADLINE_BACKSTOP_GRACE = 180

#: 「无进展」闸：单题**事件流静默**多少秒判这一格失败（0 = 关闭）。
#:
#: 2026-10-27 起四个 runner **都**认这一道闸（以前只有 DSH 认），值也从写死的 300
#: 收到 60。理由与实测见 ``config.TRACE_IDLE_STALL_SECONDS``：部分 harness 每
#: 30 秒一条 ``tick`` 心跳（历史事件流的最长事件间隔恰好 30.0 秒），60 秒 = 心跳
#: 连续漏两次；而真挂起过的格子静默在 1583 ~ 1800 秒量级，60 秒离得足够远。
IDLE_STALL_SECONDS = config.TRACE_IDLE_STALL_SECONDS

#: 「一步已起步、还没走完」时的静默上限（0 = 不另设上限）。
#: claude / codex 的 stdout 只在一步走完时才落事件、生成过程不流式也没有心跳，
#: 所以它们吃的是这一道闸而不是上面的 60 秒。实测依据见
#: ``config.TRACE_INFLIGHT_STALL_SECONDS``。
INFLIGHT_STALL_SECONDS = config.TRACE_INFLIGHT_STALL_SECONDS

#: DSH 审批请求挂起多少秒判「无人应答」（见 ``dsh_trace_eval.py`` 的 ⓪a 号看门狗）。
#: 取 90：审批一旦派发出去就没有任何后续事件，不存在「等久点会自愈」的可能，
#: 与 ⓪b 的无进展闸（要留出子 Agent 宽限期）不是一回事。90 秒足够模型走完
#: 「申请被拒 → 换工具 / 改命令」那一轮，又不会让两题的挂起吃掉整组预算。
APPROVAL_STALL_SECONDS = 90

#: 一组里每个 runner 至少留多少秒预算。减去排队/起服务的耗时后如果只剩几十秒，
#: runner 连一轮工具都跑不完，交回来的必然是「超时」——白花一次 API。
MIN_BUDGET_SECONDS = 120


# --------------------------------------------------------------------------
# Layout
# --------------------------------------------------------------------------

@dataclass
class Layout:
    root: Path
    batch_id: str

    @property
    def traces(self) -> Path:
        return batch_dir(self.root, "01_traces")

    @property
    def artifacts(self) -> Path:
        return batch_dir(self.root, "02_artifacts")

    @property
    def compile_dir(self) -> Path:
        return batch_dir(self.root, "03_compiled_assets")

    @property
    def runlogs(self) -> Path:
        return batch_dir(self.root, "04_runlogs")

    @property
    def eval_dir(self) -> Path:
        return batch_dir(self.root, "05_evaluation")

    @property
    def reports(self) -> Path:
        return batch_dir(self.root, "06_reports")

    @property
    def logs(self) -> Path:
        """全链路运行日志，与 ``01_traces`` 平级。

        跑批子进程各自的 stdout/stderr 仍在 ``01_traces/_sync/logs``；
        这里放的是**主流程**的编排日志：阶段起止、派发/收口、补跑、
        评委调用汇总、成本与产物路径。两处都需要，混成一处反而会把
        「一道题跑了什么」和「整批编排做了什么」搅在一起。
        """
        return self.root / "logs"

    def ensure(self) -> "Layout":
        for path in (self.traces, self.logs, self.artifacts, self.compile_dir,
                     self.runlogs, self.eval_dir, self.reports):
            path.mkdir(parents=True, exist_ok=True)
        return self


def make_layout(out_root: Path, batch_id: str = "") -> Layout:
    """Open a batch directory.  ``batch_id`` **must equal the directory name**.

    It used to default to ``f"SMOKE12-{stamp}"`` while the directory was named
    ``stamp``, and nothing else in the repo reads that prefix.  The two names
    then diverged along the code path you took, and both wrote reports:

      - 跑批进程（``all``）用的是 ``make_layout`` 的 ``SMOKE12-<stamp>``；
      - 离线续跑（``--run-dir``，``run_harness_eval._resolve_layout``）用的是
        ``root.name`` = ``<stamp>``。

    于是同一批在 ``06_reports/`` 落下**两套文件名**的报告——实测 20261010 批就有
    12:22（补跑前，``…-SMOKE12-20261010-095517.xlsx``）与 13:06（补跑后，
    ``…-20261010-095517.xlsx``）两代并存，而且按文件名排序陈旧那份反而排在后面，
    用 ``sorted(glob())[-1]`` 取数会**静悄悄拿到旧报告**。题集名本来就在文件名的
    ``prefix`` 段里（``Agent_Harness_Eval_<题集>_<批次>_review_p1_detail.xlsx``），batch_id 里再塞一遍纯属重复。
    """
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Layout(root=Path(out_root) / stamp, batch_id=batch_id or stamp).ensure()


# --------------------------------------------------------------------------
# Stage 1: batch
# --------------------------------------------------------------------------

def run_batch(
    layout: Layout,
    questions: Sequence[Question],
    *,
    harnesses: Sequence[str] = config.HARNESSES,
    timeout: int = config.TRACE_TIMEOUT_SECONDS,
    max_followups: int = 2,
    python: str = sys.executable,
    dry_run: bool = False,
    synchronized: bool = True,
    sync_deadline: int = SYNC_DEADLINE_SECONDS,
    idle_stall: int = IDLE_STALL_SECONDS,
    inflight_stall: int = INFLIGHT_STALL_SECONDS,
    approval_stall: int = APPROVAL_STALL_SECONDS,
    dispatch_indices: Sequence[int] | None = None,
) -> dict[str, Any]:
    """Invoke each harness runner on the shared query workbook.

    Each runner gets its own trace workbook, run directory and artifact
    directory, so they cannot overwrite one another.  A runner that exits 2 is
    a hard failure for that runner only; the others still produce results, and
    the failure is recorded rather than raised.

    ``harnesses`` is normally ``config.BATCH_HARNESSES``: the three evaluated
    platforms **plus** the Gold generator (``config.GOLD_HARNESS``), which is
    dispatched with the same contract so that it answers the same question at
    the same instant -- that is what makes its answer usable as this batch's
    dynamic Gold.  Passing only ``config.HARNESSES`` still works; it just
    leaves the batch without a dynamic Gold, and ``evaluate`` will say so.

    ``synchronized`` (default) dispatches **one question to all platforms at
    the same instant** and waits for the whole group before moving on.  The
    sequential mode launches one platform after another over the full question
    list.  Measured on the 20261009 batch, that left the three answers to the
    *same* question ``157–207`` minutes apart (median 181) — while several
    questions ask for 最新价, i.e. an answer whose correct value moves minute by
    minute.  Platform difference and market-time difference were entangled and
    could not be separated after the fact.  See ``_run_batch_synced`` for what
    alignment buys and what it costs.

    ``sync_deadline`` / ``idle_stall`` only apply to the synchronized mode: the
    first gives every platform in a group the same cut-off instant (0 = no
    cut-off at all, which has been the default since 2026-10-27); the second
    tells every runner to stop waiting on a session whose event stream has gone
    silent, while ``inflight_stall`` bounds the silence of a step that is
    already under way.

    ``dispatch_indices``（1-based）限定**这一批实际派发哪几题**，``questions`` 仍是
    本批的**完整题序**。分批跑 trace 用它：题号、``qNN`` 分片名、轨迹序号、报告行号
    全部按完整题序算，所以后面几批接着往同一个批次目录里追加时不会互相覆盖。``None``
    = 全发（默认，与历史行为一致）。
    """
    ALOG.configure(layout.logs)
    if synchronized:
        return _run_batch_synced(
            layout, questions, harnesses=harnesses, timeout=timeout,
            max_followups=max_followups, python=python, dry_run=dry_run,
            sync_deadline=sync_deadline, idle_stall=idle_stall,
            inflight_stall=inflight_stall,
            approval_stall=approval_stall,
            dispatch_indices=dispatch_indices,
        )

    if dispatch_indices is not None:
        # 顺序模式一个进程跑完整本，没法只发一部分题；分批派发的语义只在同步模式
        # 下成立。静默降级成「全发」会让第二批发出去的题把第一批的分片覆盖掉。
        raise ValueError(
            "分批派发（dispatch_indices）只支持同步模式：顺序模式下一家一个进程"
            "跑完整本，按题切分无从表达。请去掉 --no-sync 或不要分批。"
        )

    query_xlsx = write_query_workbook(questions, layout.traces / "query_testset.xlsx")
    report: dict[str, Any] = {
        "query_xlsx": str(query_xlsx), "dispatch": "sequential", "runners": {},
    }

    for harness in harnesses:
        script = config.BATCH_RUNNERS.get(harness)
        entry: dict[str, Any] = {
            "script": str(script) if script else "",
            # 角色写进批报告：Gold 生成者也在 ``runners`` 里，读报告的人要能一眼
            # 分出「第四个被测平台」和「不参评的那一个」。
            "role": "gold" if config.is_gold_harness(harness) else "evaluated",
            "ok": False,
        }
        if script is None or not Path(script).exists():
            entry["error"] = "跑批脚本不存在"
            report["runners"][harness] = entry
            continue

        trace_out = layout.traces / f"{harness}-trace.xlsx"
        command, pinned = _runner_command(
            python, script, harness, query_xlsx, trace_out,
            layout.traces / f"{harness}_runs", layout.artifacts / harness,
            timeout, max_followups,
        )
        # 顺序模式下 runner 一次跑全部题，计划模式要按**题号列表**给（同步模式是
        # 一题一进程，用 all 即可）。用与同步模式同一条 Dynamic 判据，免得两种
        # 派发方式对同一题给出不同的执行方式。
        if (harness in ("Codex", "Claude") or config.is_gold_harness(harness)
                or harness in (config.OPENCLAW_CODEX_HARNESS,
                               config.WORKBUDDY_HARNESS)):
            dynamic = [i for i, q in enumerate(questions, start=1)
                       if str(q.expected_mode or "").strip().lower() == "dynamic"]
            if dynamic:
                command += ["--plan-mode", ",".join(str(i) for i in dynamic)]
        if pinned:
            entry["model_pin"] = pinned
        entry["command"] = command
        if dry_run:
            entry.update({"ok": True, "skipped": True})
            report["runners"][harness] = entry
            continue

        started = time.time()
        completed = subprocess.run(
            command, cwd=str(config.HARNESS_EVAL_ROOT),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        entry.update({
            "exit_code": completed.returncode,
            "elapsed_seconds": round(time.time() - started, 1),
            "stdout_tail": (completed.stdout or "")[-4000:],
            "stderr_tail": (completed.stderr or "")[-4000:],
            "trace_xlsx": str(trace_out),
            "trace_exists": trace_out.exists(),
        })
        entry["ok"] = completed.returncode == 0 and trace_out.exists()
        if completed.returncode == _FATAL_EXIT:
            entry["error"] = "跑批脚本以退出码 2 结束（硬失败）"
        elif not trace_out.exists():
            entry["error"] = "未生成 trace 工作簿"
        report["runners"][harness] = entry

    return _finish_batch(layout, report)


def _runner_command(
    python: str, script: Path | str, harness: str, query_xlsx: Path,
    trace_out: Path, run_dir: Path, artifact_dir: Path,
    timeout: int, max_followups: int, *, only: int | None = None,
    idle_stall: int = 0, inflight_stall: int = 0, approval_stall: int = 0,
    plan_mode: bool = False,
) -> tuple[list[str], str]:
    """拼一次跑批脚本调用。顺序模式与同步模式共用，免得两份命令各自漂移。

    ``only`` 走脚本的 ``--only <题号>``。三个 runner 的 ``序号`` 取的是题目在
    测试集里的**原始位置**（``enumerate(questions, start=1)`` 后再按 ``--only``
    筛），不是筛选后的序号，所以单题分片合并回来序号仍然是对的。

    ``idle_stall`` / ``inflight_stall`` 现在**四个 runner 都认**（2026-10-27 起）。
    以前只有 DSH 认，理由是"另三家阻塞在自己的子进程上、进程一死调用就返回"——那个
    理由只对「进程崩了」成立，对「进程还在但事件流不再动」不成立，而那正是实测里
    真正吃掉预算的形态（历史批次里 q09 跑满 1800 秒、DSH q03 静默 1583 秒）。

    ``approval_stall`` 仍只有 DSH 认：模型申请沙箱提权（``sandbox_permissions``）时
    ``dsh-user-approval`` 会派发 ``approval/request`` waterfall 等人答复，而无 UI
    环境下没有应答者，waterfall 永久排队、事件流就此静默。20261014 批次 q04/q09
    两个平台 90 秒交卷、DSH 挂到空转闸才被切停，输出区为空。这条闸只负责
    **把原因说清**，根治在 runner 侧的 ``--approval-mode deny``。

    ``approval``（Claude 专用）由 ``config.CLAUDE_APPROVAL`` 决定，空串表示不传、
    用 runner 自己的默认值（``mcp-auto``）。跑批侧默认给 ``bypass``：``mcp-auto``
    的 auto 模式要调一个本机不可用的安全分类器，会把 ``Task``/``Agent`` 一律拒掉，
    整格报废（见 ``config.CLAUDE_APPROVAL``）。
    """
    command = [
        python, str(script),
        "--questions-xlsx", str(query_xlsx),
        "--out", str(trace_out),
        "--run-dir", str(run_dir),
        "--artifact-dir", str(artifact_dir),
        "--timeout", str(timeout),
        "--max-followups", str(max_followups),
    ]
    if idle_stall:
        command += ["--idle-stall", str(idle_stall)]
    # 四个 runner 都把「一步已起步、还没走完」当在途，用这一档当上限。
    # DSH 2026-10-27 起也认：此前它只把子 Agent 未收口抬到 SUBAGENT_GRACE，
    # 生成阶段的静默仍吃 60 秒闸，而 dsh 的事件流不流式、单步生成 40~90 秒是常态
    # （见 dsh_trace_eval.INFLIGHT_STALL_SECONDS）。
    if inflight_stall:
        command += ["--inflight-stall", str(inflight_stall)]
    if harness == "DSH" and approval_stall:
        command += ["--approval-stall", str(approval_stall)]
    if harness == "Claude" and config.CLAUDE_APPROVAL:
        command += ["--approval", config.CLAUDE_APPROVAL]
    if (harness in ("Codex", "Claude") or config.is_gold_harness(harness)
            or harness in (config.OPENCLAW_CODEX_HARNESS,
                           config.WORKBUDDY_HARNESS)) and plan_mode:
        # Codex 在非交互 exec 下没有真·plan 模式入口（实测三种配置键全非法），
        # 所以 Dynamic 题走提示词注入模拟，见 codex_trace_eval.PLAN_MODE_PREFIX。
        # Claude 那边的理由不同但结论一样：它**有**真 plan 模式入口，可退出 plan
        # 要走 ``ExitPlanMode`` 审批，而本脚本一律走非交互审批——请求会被当场拒掉、
        # 整题停在计划上。两个 runner 于是共用同一套提示词模拟。
        #
        # Gold 生成者（Claude）也必须一起开：Dynamic 题上它答的是同一道题，
        # 不给它同一种执行方式，它交出来的就不是「同一条条件下的另一份作答」，
        # 而这份 Gold 与被测答案的可比性全靠这一条。
        command += ["--plan-mode", "all" if only is None else str(only)]
    # 逐家的额外参数（配置文件里的 [runners.<家>]，见 config.RUNNER_EXTRA_ARGS）。
    # 目前 OpenClaw-Codex 与 WorkBuddy 用得上：需要指定 agent id / 配置文件 /
    # state 根或后端凭证；地址、身份与路径都从配置来。
    command += config.RUNNER_EXTRA_ARGS.get(harness, [])
    pinned = config.model_pin_for(harness)
    if pinned:
        # Align the control condition: without this the harness would run on
        # whatever model its own default selects, and the comparison would
        # measure the model as much as the harness.
        command += ["--model", pinned]
    if only is not None:
        command += ["--only", str(only)]
    return command, pinned


#: 同步模式下每题每平台的分片工作簿放这里。文件名和目录名都**刻意不含
#: ``trace``**：``runlog.find_trace_workbooks()`` 用 ``rglob`` 递归找
#: ``<agent>_trace_*.xlsx`` / ``<Harness>-trace.xlsx``，分片要是撞上这两种形状，
#: 只跑完一题的半个批次就会被当成完整批次读进评测，静默少 11 题。
_SYNC_DIR = "_sync"


def _sync_paths(layout: Layout) -> tuple[Path, Path]:
    parts = layout.traces / _SYNC_DIR
    logs = parts / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    return parts, logs


def _merge_shards(shards: Sequence[Path], out: Path,
                  unreadable: list[str] | None = None) -> dict[str, int]:
    """把单题分片并成一份完整 trace 工作簿。返回每张表并进去的数据行数。

    **一次调用只并一个平台的分片**。三个 runner 的 ``汇总`` / ``工具调用明细`` /
    ``子Agent*`` 表头逐字节相同，但 ``诊断`` 表各平台列不同（有的写「服务端/会话
    摘要」、有的写「stderr 摘要」、有的写「服务端日志/错误摘要」）——跨平台混并会被
    表头检查拦下。

    分片出自**同一个 runner**，表头逐字节相同，所以合并就是「表头取第一份、
    数据行按题号顺序追加」。不去重、不重排、不改 ``序号``：序号是题目在测试集里的
    位置，也是各明细表连回 ``汇总`` 的键，动它就把连接打断了。

    表头样式、列宽、行高、``freeze_panes`` 都从分片原样搬——合并出来的工作簿要跟
    runner 自己写出来的看起来是同一个东西，否则人工核对时会怀疑是不是两份数据。

    表头对不上就**抛错**，不静默并。分片来自不同版本的脚本时按列名硬并，会让下游
    ``read_trace_workbook()`` 读到错列，那比合并失败难查得多。

    **读不出的分片跳过，不抛错**（给了 ``unreadable`` 就把文件名与读不出的原因记进
    去）：一份半截的工作簿不该决定「这一批到底有没有轨迹」。20261016 那批就是这么
    丢的——某份 trace 写到一半（平台输出里夹着孤立代理项，``wb.save()`` 编不进
    UTF-8），这里 ``load_workbook`` 抛 ``KeyError``，于是同批**全部** trace 一份
    都没落，``batch_report.json`` 也跟着没有。缺格该由调用方披露、由 ``repair_gaps``
    补，而不是让最后一次 merge 把整批判死。
    """
    from copy import copy

    from openpyxl import Workbook, load_workbook

    present = [p for p in shards if p.exists()]
    if not present:
        raise RuntimeError(f"没有可用的分片工作簿（{len(shards)} 个候选全部缺失）")

    def _paste_style(src_cell, dst_cell) -> None:
        """把样式逐项搬到目标单元格上。

        **不能写 ``dst._style = copy(src._style)``**：``_style`` 是 StyleArray，
        里面存的是**指向所属工作簿共享样式表的下标**。跨工作簿搬下标，目标工作簿的
        表里没有这些下标，保存时才炸（``stylesheet.write_stylesheet`` 抛
        ``IndexError: list index out of range``——合并时踩到过）。逐项赋值会让
        openpyxl 在目标工作簿里重新登记这些字体/填充/边框。
        """
        dst_cell.font = copy(src_cell.font)
        dst_cell.fill = copy(src_cell.fill)
        dst_cell.border = copy(src_cell.border)
        dst_cell.alignment = copy(src_cell.alignment)
        dst_cell.number_format = src_cell.number_format

    merged = Workbook()
    merged.remove(merged.active)
    headers: dict[str, tuple] = {}
    counts: dict[str, int] = {}

    for shard in present:
        try:
            source = load_workbook(shard)
        except Exception as exc:
            if unreadable is not None:
                unreadable.append(
                    f"{shard.name}（{type(exc).__name__}: {str(exc)[:120]}）")
            continue
        try:
            for name in source.sheetnames:
                sheet = source[name]
                rows = list(sheet.iter_rows(values_only=True))
                if not rows or rows[0] is None:
                    continue
                header = tuple(rows[0])
                if name not in headers:
                    headers[name] = header
                    target = merged.create_sheet(name)
                    for col, title in enumerate(header, start=1):
                        cell = target.cell(row=1, column=col, value=title)
                        _paste_style(sheet.cell(row=1, column=col), cell)
                    for letter, dim in sheet.column_dimensions.items():
                        if dim.width:
                            target.column_dimensions[letter].width = dim.width
                    target.freeze_panes = sheet.freeze_panes
                    counts[name] = 0
                elif header != headers[name]:
                    raise RuntimeError(
                        f"{shard.name} 的「{name}」表头与先前分片不一致，合并中止。\n"
                        f"  先前：{headers[name]}\n  本次：{header}\n"
                        "两种成因：① 把**不同平台**的分片并进了同一份工作簿"
                        "（「诊断」表本来就各平台不同列，合并必须按平台各自做一次）；"
                        "② 跑批脚本改过列而旧分片还留着。")
                target = merged[name]
                for offset, values in enumerate(rows[1:], start=2):
                    if values is None or all(v is None for v in values):
                        continue
                    row_no = target.max_row + 1
                    for col, value in enumerate(values, start=1):
                        cell = target.cell(row=row_no, column=col, value=value)
                        _paste_style(sheet.cell(row=offset, column=col), cell)
                    height = sheet.row_dimensions[offset].height
                    if height:
                        target.row_dimensions[row_no].height = height
                    counts[name] += 1
        finally:
            source.close()

    merged.save(out)
    return counts


def _finish_batch(layout: Layout, report: dict[str, Any]) -> dict[str, Any]:
    """落 ``batch_report.json``。两种派发模式共用同一条出口。

    **并入旧报告而不是覆盖**：分批跑 trace（``batch --testset A,B --run-dir D``
    接着 ``--testset C,D``）时，第一批的派发记录不能因为第二批落下而消失——最后
    那一步（``all --skip-batch``）与补跑判据读的都是这份文件。题号在整个批次里稳定
    （见 ``_run_batch_synced`` 的说明），所以按题号合并：同题重复派发时新的覆盖旧的。
    """
    path = layout.traces / "batch_report.json"
    prior: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            prior = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            prior = {}
    if prior:
        for harness, old in (prior.get("runners") or {}).items():
            if not isinstance(old, dict):
                continue
            entry = report.setdefault("runners", {}).setdefault(harness, {})
            merged_questions = dict(old.get("questions") or {})
            merged_questions.update(entry.get("questions") or {})
            if merged_questions:
                entry["questions"] = merged_questions
        merged_dispatch = dict(prior.get("questions") or {})
        merged_dispatch.update(report.get("questions") or {})
        if merged_dispatch:
            report["questions"] = merged_dispatch
        report["merged_with_prior"] = True
        # 失败题号要按**合并后**的题表重算：只按本批那几题算，读报告的人会以为
        # 前几批跑崩的格子不存在。
        for entry in (report.get("runners") or {}).values():
            if not isinstance(entry, dict):
                continue
            bad = sorted(q for q, d in (entry.get("questions") or {}).items()
                         if isinstance(d, dict) and d.get("exit_code"))
            if bad:
                entry["failed_questions"] = bad
    path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def _read_start_times(path: Path) -> dict[int, str]:
    """从一份 trace 工作簿读 ``{题号: 开始时间}``。读不到就返回空，不影响跑批结论。"""
    try:
        from openpyxl import load_workbook

        workbook = load_workbook(path, read_only=True)
        try:
            sheet = workbook["汇总"]
            rows = sheet.iter_rows(values_only=True)
            header = list(next(rows))
            if "开始时间" not in header:
                return {}
            at = header.index("开始时间")
            out: dict[int, str] = {}
            for raw in rows:
                if raw is None or raw[0] is None:
                    continue
                try:
                    index = int(float(str(raw[0]).strip()))
                except ValueError:
                    continue
                out[index] = str(raw[at] or "").strip()
            return out
        finally:
            workbook.close()
    except Exception:
        # 只是给报告补一个观测值，不值得为它把跑批判成失败。
        return {}


def _dispatch_skew(
    starts: dict[str, dict[int, str]],
    refilled: Sequence[tuple[str, int]] = (),
) -> dict[str, Any]:
    """同一题在各平台**实际开始时间**的最大跨度（秒）。

    同步模式对齐的是**派发**，不是答案的开始时刻：每个 runner 还要起进程、连网关，
    DSH 甚至要先拉起自己的服务。所以这里不声明「已对齐」，而是去 trace 里量出来——
    对齐有没有生效看这个数。

    ``refilled`` 是补跑过的格子 ``[(平台, 题号), ...]``。补跑天生晚于原始派发（隔了
    几十分钟到几小时都正常），把它们混进同一个跨度里，``max_spread_seconds`` 就只反映
    「我什么时候补的洞」，不再反映同步派发有没有生效。所以 tagged 之外再分一刀：
    ``max_spread_seconds`` 只统计**整题都没补跑**的题，含补跑的题单独列在
    ``refilled_questions`` 里，跨度照算但另报 ``max_spread_seconds_with_refill``。
    """
    refilled_by_question: dict[int, list[str]] = {}
    for harness, index in refilled:
        refilled_by_question.setdefault(index, []).append(harness)

    per_question: dict[str, Any] = {}
    indexes = sorted({i for mapping in starts.values() for i in mapping})
    for index in indexes:
        stamps = {h: m[index] for h, m in starts.items() if m.get(index)}
        if len(stamps) < 2:
            continue
        try:
            moments = [datetime.strptime(v, "%Y-%m-%d %H:%M:%S") for v in stamps.values()]
        except ValueError:
            continue
        row: dict[str, Any] = {
            "spread_seconds": round((max(moments) - min(moments)).total_seconds(), 1),
            "earliest": min(stamps, key=lambda k: stamps[k]),
            "starts": stamps,
        }
        if index in refilled_by_question:
            row["refilled"] = sorted(refilled_by_question[index])
            row["note"] = ("这一格是补跑的，派发时刻晚于同题其它平台，"
                           "跨度不代表同步效果")
        per_question[f"q{index:02d}"] = row

    clean = [v["spread_seconds"] for v in per_question.values() if "refilled" not in v]
    every = [v["spread_seconds"] for v in per_question.values()]

    def _median(values: list[float]) -> float | None:
        return sorted(values)[len(values) // 2] if values else None

    return {
        "questions": per_question,
        "max_spread_seconds": max(clean) if clean else None,
        "median_spread_seconds": _median(clean),
        "questions_without_refill": len(clean),
        "max_spread_seconds_with_refill": max(every) if every else None,
        "refilled_questions": sorted(f"q{i:02d}" for i in refilled_by_question),
    }


def _child_env() -> dict[str, str]:
    """给 runner 子进程的环境：① stdout 无缓冲；② stdout 用 UTF-8；③ 钉住 BLAS 线程数。

    ① 同步模式把每个 runner 的输出重定向到各自的日志文件，而 CPython 面对**非 TTY**
    时是块缓冲（约 8KB）：进程不退出，日志就一直是空的。实测 20261010 q04 的 Codex
    跑了十分钟，日志里只有派发时我写进去的那行命令——活着还是卡死，看不出来。
    并发模式下这份日志是唯一的过程证据，不能等到收口才出现。

    ② 重定向时 CPython 按 locale 选编码，这台机器是 cp936（GBK），而 GBK 装不下
    runner 打印的 ``⚠ ✅ ❌``。实测直接崩：``print("⚠")`` →
    ``UnicodeEncodeError: 'gbk' codec can't encode character '\\u26a0'``、退出码 1。
    踩雷的正好是**最不能崩的那几行**——Codex 的 ``⚠ 网关瞬时故障（第 N 次尝试）``
    在重试路径上，网络一抖就先把自己打死，凭空多出一个洞。部分 runner 的 ``main()``
    里有 ``sys.stdout.reconfigure`` 兜住，Codex 原先没有（已补）；这层环境变量是给
    三个 runner 和以后新增的 runner 一起兜底，别让下一个手再踩一遍。
    副作用：日志从这批起是 UTF-8，``20261010-095517`` 那批老日志是 GBK，读时要分支。

    ③ 把 BLAS 线程数钉死。并发派发真正付的代价是**物理内存**（历史批次里 q03 死于
    ``OpenBLAS error: Memory allocation still failed after 10 retries``，DSH q02 死于
    node ``Fatal process out of memory: Zone``），而 OpenBLAS 会**按核数**预分配每线程
    的工作缓冲——16 核机器上三个 runner 同时起来就是三份这样的缓冲。这三个 runner 都是
    网络阻塞型（等网关、等子进程），矩阵运算量约等于零，钉到 1 线程不损失任何吞吐，
    只腾出内存。治不了 node 那侧，但 OOM 是压死骆驼的最后一根稻草式的失败，
    能少要一点是一点。
    """
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    for key in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        env.setdefault(key, "1")
    return env


def _kill_tree(pid: int) -> None:
    """杀掉进程及其子进程。Windows 上必须带 ``/T``：runner 自己还挂着网关/CLI 子进程。"""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, timeout=30)
        else:
            os.killpg(os.getpgid(pid), 9)
    except Exception:
        try:
            os.kill(pid, 9)
        except Exception:
            pass


def _wait_or_kill(proc: "subprocess.Popen",
                  wait_seconds: float | None) -> tuple[int, bool]:
    """等一个 runner 退出；超过 ``wait_seconds`` 就按进程树杀，返回 ``(退出码, 是否被杀)``。

    ``wait_seconds`` 为 ``None`` / 0 表示**不限墙钟**，一直等到进程自己退出——2026-10-27
    起不设固定窗口时走的就是这条路径（死活改由各 runner 自己的无进展闸判，见
    ``IDLE_STALL_SECONDS``）。

    这道闸是**兜底**：任何一家把预算算错（20261018 那批 Claude 的多轮澄清就给每一轮
    各发了一份完整 ``--timeout``，q07 因此跑了 2114.9 秒），整组就会一起停在那一格上，
    后面 11 题全等着。宁可留一格失败，也不要让一道题堵住一整批。返回码用 124 表示
    「被终止」，与 ``code == 0`` 区分开。
    """
    if not wait_seconds:
        return proc.wait(), False
    try:
        return proc.wait(timeout=max(1.0, wait_seconds)), False
    except subprocess.TimeoutExpired:
        pass
    _kill_tree(proc.pid)
    try:
        return proc.wait(timeout=60), True
    except subprocess.TimeoutExpired:
        return 124, True


def _dispatch_group(
    members: dict[str, int], *, python: str, query_xlsx: Path, parts_dir: Path,
    logs_dir: Path, layout: Layout, max_followups: int, timeout: int,
    deadline_at: float = 0.0, idle_stall: int = IDLE_STALL_SECONDS,
    inflight_stall: int = INFLIGHT_STALL_SECONDS,
    approval_stall: int = APPROVAL_STALL_SECONDS,
    plan_mode_indices: frozenset[int] = frozenset(),
    shard_dir: Path | None = None,
    log_suffix: str = "",
) -> dict[str, dict[str, Any]]:
    """同一瞬间发出一组 runner，等它们全部收口；返回 ``{平台: 明细}``。

    ``members`` 是 ``{平台: 题号}``。正常同步批里一个组就是「同一题 × 同一批 runner」
    （默认 4 家：三家被测 + Gold 生成者）；补跑批里一个组是「同一题 × 只把缺的那几家」。
    组内并发、组间串行，所以内存峰值恒等于派发的 runner 数，补跑不会比原始批多压一份
    ——历史批次里 q03 / DSH q02 是几家
    并发时机器内存见底打死的（``OpenBLAS ... Memory allocation still failed`` /
    node ``Fatal process out of memory: Zone``），加压是这里唯一要防的复发因素。

    ``shard_dir`` / ``log_suffix`` 是给**补跑**用的：整题重发时先把新结果写到
    旁路目录、日志也另起一份，等它证明自己可用再覆盖正式分片。直接原地覆盖的话，
    一次补跑失败就会把本来跑好的那一家也一起弄丢——而整题重发的初衷是修洞，
    不是拿好格子去赌。

    ``deadline_at`` 是这一组的**绝对截止时刻**（epoch 秒，0=不启用）。非零时每个
    runner 的 ``--timeout`` 取「距截止还剩多久」，三家因此在同一条墙钟线上收口——
    作答窗口等长。这比只对齐开始时刻更严：开始对齐了，慢的那个仍然能一个人多跑
    二十分钟（实测 q03 DSH 1800s vs 另两家 <90s），窗口不等长的时候「谁答得全」
    里就混进了「谁有更多时间翻资料」。不启用时退回各 runner 自己的 ``timeout``。
    """
    results: dict[str, dict[str, Any]] = {}
    live: dict[str, tuple[subprocess.Popen, Path, int]] = {}
    group_started = time.time()
    target_dir = Path(shard_dir) if shard_dir else parts_dir

    for harness, index in members.items():
        shard = target_dir / f"{harness}.q{index:02d}.shard.xlsx"
        budget = timeout
        if deadline_at:
            budget = max(MIN_BUDGET_SECONDS, int(round(deadline_at - time.time())))
        command, _pinned = _runner_command(
            python, config.BATCH_RUNNERS[harness], harness, query_xlsx, shard,
            layout.traces / f"{harness}_runs", layout.artifacts / harness,
            budget, max_followups, only=index, idle_stall=idle_stall,
            inflight_stall=inflight_stall,
            approval_stall=approval_stall,
            plan_mode=index in plan_mode_indices,
        )
        log_path = logs_dir / f"{harness}.q{index:02d}{log_suffix}.log"
        # 并发跑就不能用 PIPE 收输出：管道缓冲（Windows 上约 64KB）写满后进程会
        # 阻塞在写上，而我正排在后面等前一个进程结束——三方互等就是死锁。
        # 各自落一个日志文件没有这个问题，事后取尾部即可。
        log_path.write_text("$ " + " ".join(command) + "\n", encoding="utf-8")
        ALOG.info(
            "dispatch", "派发 runner", question=index, harness=harness,
            budget_seconds=budget, log=str(log_path),
            command=" ".join(command),
        )
        with open(log_path, "a", encoding="utf-8", errors="replace") as handle:
            proc = subprocess.Popen(
                command, cwd=str(config.HARNESS_EVAL_ROOT), env=_child_env(),
                stdout=handle, stderr=subprocess.STDOUT,
            )
        live[harness] = (proc, log_path, budget)

    for harness, (proc, log_path, budget) in live.items():
        index = members[harness]
        # 收尾宽限按**绝对截止时刻**算，不按 budget：budget 是它派发那一刻算出来的
        # 剩余量，而几家的派发时刻差了几秒，各自再加一次宽限就会让组内收口再错开。
        if deadline_at:
            wait_for = deadline_at + DEADLINE_BACKSTOP_GRACE - time.time()
        elif budget <= 0:
            # 不限墙钟（2026-10-27 起的默认）：这一格该跑多久就跑多久，死活由
            # runner 自己的无进展闸判。管线这层不再设兜底截止——设了就还是要按
            # 钟表切，那正好是这一批要去掉的东西。
            wait_for = None
        else:
            wait_for = budget + DEADLINE_BACKSTOP_GRACE
        code, killed = _wait_or_kill(proc, wait_for)
        ALOG.info(
            "dispatch", "runner 收口", question=index, harness=harness,
            exit_code=code, killed=bool(killed), log=str(log_path),
            waited_seconds=round(time.time() - group_started, 1),
        )
        tail = log_path.read_text(encoding="utf-8", errors="replace")[-4000:]
        shard = target_dir / f"{harness}.q{index:02d}.shard.xlsx"
        detail: dict[str, Any] = {
            "exit_code": code,
            "elapsed_seconds": round(time.time() - group_started, 1),
            "shard": str(shard),
            "shard_exists": shard.exists(),
            "log": str(log_path),
            "stdout_tail": tail,
            "timeout_used": budget,
        }
        if killed:
            detail["backstop_killed"] = True
            detail["error"] = (f"超过统一截止仍未收口，管线已按进程树终止"
                               f"（预算 {budget}s + 宽限 {DEADLINE_BACKSTOP_GRACE}s）")
        elif code == _FATAL_EXIT:
            detail["error"] = "跑批脚本以退出码 2 结束（硬失败）"
        elif not shard.exists():
            detail["error"] = "未生成分片工作簿"
        results[harness] = detail
        print(f"  q{index:02d} {harness:<6} "
              f"{'ok' if code == 0 and shard.exists() else 'FAILED'} "
              f"{detail['elapsed_seconds']}s（预算 {budget}s）")

    return results


def _finalize_shards(
    layout: Layout, report: dict[str, Any], entries: dict[str, dict[str, Any]],
    runnable: Sequence[str], questions: Sequence[Question],
    refilled: Sequence[tuple[str, int]] = (),
    dispatched: Sequence[int] | None = None,
) -> dict[str, Any]:
    """把各平台的单题分片并成完整工作簿，量派发偏差，落 ``batch_report.json``。

    分片缺就缺着并——``_merge_shards`` 只并存在的那些，缺多少记在
    ``shards_missing``，跑批失败题号记在 ``failed_questions``。这里不补空行也不降分：
    少一格是事实，把它读成「该平台这题 0 分」才是造假。

    ``dispatched`` 是**本批实际派发**的题号（``None`` = 全集）。合并的输入始终是
    目录里该平台的**全部**分片，不是本批那几片：分批跑 trace 时，前几批落下的分片
    要一起并进来，否则这一批的合并工作簿会把前几批的轨迹顶掉。缺格计数则按
    ``dispatched`` 口径另记一组 ``batch_shards_*``——分批跑时「后面的批次还没跑」
    和「这一批跑了但没出片」是两件事，混成一个数会误导。
    """
    starts: dict[str, dict[int, str]] = {}
    completeness: dict[str, dict[str, list[str]]] = {}
    wanted = set(int(i) for i in dispatched) if dispatched is not None else None
    for harness in runnable:
        trace_out = layout.traces / f"{harness}-trace.xlsx"
        shards = [layout.traces / _SYNC_DIR / f"{harness}.q{i:02d}.shard.xlsx"
                  for i in range(1, len(questions) + 1)]
        got = [s for s in shards if s.exists()]
        entry = entries[harness]
        # 角色写进批报告：Gold 生成者也在 ``runners`` 里，没有这一项，读报告的人
        # 会把它当成第四个被测平台——而它没有分数、不进排名，两者混起来看会把
        # 「谁强」这件事整体看歪。
        entry["role"] = "gold" if config.is_gold_harness(harness) else "evaluated"
        entry["trace_xlsx"] = str(trace_out)
        entry["shards_found"] = len(got)
        entry["shards_missing"] = len(shards) - len(got)
        if wanted is not None:
            this_batch = [shards[i - 1] for i in sorted(wanted)
                          if 1 <= i <= len(shards)]
            present = sum(1 for s in this_batch if s.exists())
            entry["batch_shards_found"] = present
            entry["batch_shards_missing"] = len(this_batch) - present
        unreadable: list[str] = []
        try:
            entry["merged_sheets"] = _merge_shards(got, trace_out, unreadable)
            entry["trace_exists"] = trace_out.exists()
        except RuntimeError as exc:
            entry["error"] = str(exc)
            entry["trace_exists"] = False
        if unreadable:
            entry["shards_unreadable"] = unreadable
        bad = sorted(q for q, d in entry["questions"].items() if d.get("exit_code"))
        entry["failed_questions"] = bad
        entry["ok"] = bool(entry.get("trace_exists")) and not entry.get("error")
        if bad:
            entry["error"] = (f"{entry.get('error') or ''} {len(bad)} 题跑批失败："
                              f"{'、'.join(bad)}").strip()
        ALOG.info(
            "batch", "平台分片合并", harness=harness, ok=bool(entry.get("ok")),
            shards_found=entry.get("shards_found"),
            shards_missing=entry.get("shards_missing"),
            failed_questions=bad, trace=str(trace_out),
        )

        # 跑批脚本退出码 0 只说明**脚本**没崩，不代表**题**跑成了。codex 在
        # `turn.failed` 后仍以 0 退出（错误记在事件流与轨迹行的状态列里），所以
        # 20261014 那批 Codex 12 题里废了 10 题，这里却报 `failed_questions: []`、
        # `ok: true`——一份绿色的分片报告把整片失败遮住了。这里补一道按**轨迹状态列**
        # 的判据，只加披露字段，不改判批次合格与否。
        if trace_out.exists() and not entry.get("framework_failed_questions"):
            try:
                book = read_trace_workbook(trace_out, harness)
                by_index = {q.seq_in_round: q for q in questions}
                bad_rows: list[str] = []
                salvaged: dict[str, str] = {}
                for row in book.rows:
                    status = (row.status or "").strip()
                    if not status:
                        continue
                    if not (any(t in status.lower() for t in _BAD_STATUS_TOKENS)
                            or not status_is_ok(status)):
                        continue
                    # 超时但产物足以评分：这格照样进后续评测，不能继续挂
                    # “框架失败”。报告里单列 salvaged_questions，既保留超时
                    # 事实，又不把它和真的跑崩混成一类。
                    if any(t in status.lower() for t in _TIMEOUT_STATUS_TOKENS):
                        why = _salvage_reason(
                            row, by_index.get(row.index),
                            layout.artifacts / harness / f"q{row.index:02d}")
                        if why:
                            salvaged[f"q{row.index:02d}"] = f"状态「{status}」，但{why}"
                            continue
                    bad_rows.append(f"q{row.index:02d}")
                if bad_rows:
                    entry["framework_failed_questions"] = sorted(bad_rows)
                if salvaged:
                    entry["salvaged_questions"] = salvaged
            except Exception as exc:  # 读不出不阻断合并，如实记
                entry["framework_failed_questions"] = [f"（读取失败）{exc}"[:200]]
        starts[harness] = _read_start_times(trace_out)

        # 采集完整性门禁（用户第 3 项）。**只披露、不改判合格与否**：补不补某格
        # 由 _cell_health 决定，这里报的是「这格自称跑完了、但轨迹缺了什么」。
        if trace_out.exists():
            try:
                book = read_trace_workbook(trace_out, harness)
                # TraceRow.index 与 Question.seq_in_round 是同一个口径：都是
                # 1-based 的题号（见 runlog.match_questions 的位置回退分支）。
                # Question 上没有 index 这个字段，写成 q.index 会抛
                # AttributeError 并被下面的 except 吞成「（读取失败）」——
                # 门禁整批报废、却只在控制台留一句「4 格有缺口」。
                by_index = {q.seq_in_round: q for q in questions}
                per_question = {
                    f"q{row.index:02d}": _trace_completeness(
                        row, by_index.get(row.index))
                    for row in book.rows
                }
                per_question = {k: v for k, v in per_question.items() if v}
                if per_question:
                    completeness[harness] = per_question
            except Exception as exc:  # 读不出不阻断合并，如实记
                completeness[harness] = {"（读取失败）": [str(exc)[:200]]}

    if completeness:
        report["trace_completeness"] = completeness
        gaps = sum(len(v) for v in completeness.values())
        print(f"  ⚠ 采集完整性：{gaps} 格有缺口，"
              "详见 batch_report.json 的 trace_completeness")
    else:
       # 按**已并进轨迹的格数**报，而不是按「平台数 × 题数」：分批跑 trace 时后几批
       # 还没跑，按全集报会读成「一整批都过了门禁」。
       merged_cells = sum(int(entries[h].get("shards_found") or 0) for h in runnable)
       full_cells = len(runnable) * len(questions)
       tail = ("" if merged_cells >= full_cells else
               f"（本批只跑了一部分：{merged_cells}/{full_cells} 格，分批跑 trace 时正常）")
       print(f"  采集完整性：{merged_cells} 格轨迹均通过完整性门禁{tail}")

    # 分片退出码全 0、但轨迹状态列写着失败——20261014 批次的 Codex 就是这样：
    # 12 题废了 10 题，分片报告却一片绿。这里单独吵一句，免得又被遮住。
    for harness in runnable:
        fw_bad = entries[harness].get("framework_failed_questions") or []
        if fw_bad:
            print(f"  ⚠ {harness}：{len(fw_bad)} 题轨迹状态为失败，但分片退出码为 0"
                  f"（{('、'.join(fw_bad))[:120]}）——见 batch_report.json 的 "
                  f"runners.{harness}.framework_failed_questions")
    # 读不出的分片被跳过并了——不吵一句的话，轨迹里就静悄悄少一行，
    # 而「少一行」与「这题跑挂了」在下游看起来一模一样。
    for harness in runnable:
        broken = entries[harness].get("shards_unreadable") or []
        if broken:
            print(f"  ⚠ {harness}：{len(broken)} 份分片读不出，已跳过未并入轨迹"
                  f"（{broken[0][:100]}）——补跑用 repair；细节见 batch_report.json 的 "
                  f"runners.{harness}.shards_unreadable")

    report["dispatch_skew"] = _dispatch_skew(starts, refilled)
    skew = report["dispatch_skew"]["max_spread_seconds"]
    print("  同题实际开始时间最大跨度："
          + ("未知（开始时间列读不出）" if skew is None else f"{skew:g} 秒")
          + "（顺序模式下这一项通常是几十分钟）")
    return _finish_batch(layout, report)


def _run_batch_synced(
    layout: Layout,
    questions: Sequence[Question],
    *,
    harnesses: Sequence[str],
    timeout: int,
    max_followups: int,
    python: str,
    dry_run: bool,
    sync_deadline: int = SYNC_DEADLINE_SECONDS,
    idle_stall: int = IDLE_STALL_SECONDS,
    inflight_stall: int = INFLIGHT_STALL_SECONDS,
    approval_stall: int = APPROVAL_STALL_SECONDS,
    dispatch_indices: Sequence[int] | None = None,
) -> dict[str, Any]:
    """按题同步派发：同一道题同一瞬间发给所有平台，等全组收口再进下一题。

    为什么默认走这条：顺序模式下三个平台各自把 12 题跑完，同一道题的三次作答实测隔着
    **157–207 分钟**（中位 181；20261009 批次，从冻结的 ``开始时间`` 列量出来的），
    而题面问的是「最新价」。那种批次里平台差异和市场时间差异混在一起，事后分不开。

    换来的东西和付出的代价都要讲清楚：

    * **省时间**。总耗时从 Σ(各平台全程) 变成 Σ(每题最慢的平台)。
    * **并发压力上升，这是新引入的混杂因素**。三个平台同时打 gildata 网关，瞬时
      请求率是顺序模式的数倍。20261009 里 DSH 单独跑 q08 时子 Agent 就已撞上网关的
      ``-32000`` 并发限制（过程说明 17.2），同步模式下更容易撞。撞了会推高重试与
      失败次数——这正是本轮新加的 ``13_调用结果计数`` 要看的。同步批次跑完先去那张
      表比并发错误数，再决定分数能不能横着比。
    * 对齐的是派发时刻、不是开始时刻，差多少由 ``_dispatch_skew`` 量出来写进
      ``batch_report.json``，不靠声明。
    * **开始一致不等于窗口一致**，所以还有 ``sync_deadline``：一组共用一条截止线，
      每个 runner 的 ``--timeout`` 是「距截止还剩多久」，三家同刻收口。这一条是
      实测出来的——q03 那组有的平台 3 分、4 分内交卷，DSH 因为
      会话不再产出事件却仍在等，一个人跑到 1800 秒超时才停，整组被拖 26 分钟，
      而且那道题的「作答窗口」变成了 20:1。窗口不等长时，答案完整度里混进了
      「谁有更多时间翻资料」。
    * 白等由**每个 runner 自己**的 ``--idle-stall`` / ``--inflight-stall`` 兜住
      （``IDLE_STALL_SECONDS`` / ``INFLIGHT_STALL_SECONDS``，见 ``_runner_command``）：
      事件流静默够久就按现状收工、状态记「无进展」。2026-10-27 之前只有 DSH 有这道
      闸，另外三家的理由是"阻塞在自己的子进程上、进程一死就返回"——那理由只对
      「进程崩了」成立，对「进程还在但事件流不再动」不成立，而后者才是实测里真正
      吃掉预算的形态（历史批次里 q09 白等 1800 秒）。

    单题一进程、输出各落各的文件，所以不存在两个进程写同一个工作簿的竞争；
    ``qNN.jsonl`` / ``qNN.meta.json`` 按题号天然分开了。

    ``harnesses`` 在这里可能是 4 家而不是 3 家：Gold 生成者（``config.GOLD_HARNESS``）
    也按同一瞬间、同一题面发出去，因为它的作答就是本批的动态 Gold。**峰值并发因此是
    平台数而不是 3**——多一台机器同时在跑，见 ``_child_env`` 为什么把三个线程池都
    钉成 1：并发的真实代价是物理内存，不是 CPU。
    """
    query_xlsx = write_query_workbook(questions, layout.traces / "query_testset.xlsx")
    parts_dir, logs_dir = _sync_paths(layout)

    # 哪些题是 Dynamic（需规划收敛型）。题号取它在题集里的原始位置，
    # 与 runner 的 `--only` 口径一致。Codex 只在 Dynamic 题上开计划模式
    # （用户第 6 项）——Direct 题本就该短路径回答，给它们加计划前缀会改变
    # 被比较的行为本身。Gold 生成者（Claude）同理：它答的是同一道 Dynamic 题，
    # 执行方式与 Codex 对齐才有「同条件下的另一份作答」可比。
    plan_mode_indices = frozenset(
        i for i, q in enumerate(questions, start=1)
        if str(q.expected_mode or "").strip().lower() == "dynamic"
    )

    # 本批派发的题号。默认全发；分批跑 trace 时是本批 ``--testset`` 那几份的题
    # （``run_harness_eval._stage_dispatch`` 算好传进来）。题号按**完整题序**取，
    # 所以 ``qNN`` 分片名、轨迹序号与报告行号跨批次始终指向同一道题——这正是
    # 「第二批接着往同一个批次目录里追加」不会互相覆盖的前提。
    indices = (
        list(range(1, len(questions) + 1)) if dispatch_indices is None
        else sorted({int(i) for i in dispatch_indices})
    )

    ALOG.info(
        "batch", "同步跑批开始", questions=len(questions), dispatching=len(indices),
        harnesses=list(harnesses), timeout_seconds=timeout,
        sync_deadline_seconds=sync_deadline or None,
        dry_run=bool(dry_run), query_xlsx=str(query_xlsx),
    )
    report: dict[str, Any] = {
        "query_xlsx": str(query_xlsx),
        "dispatch": "synchronized",
        # 本批实际派发哪几题。分批跑 trace 时这一项不是全集；题号仍是**完整题序**
        # 里的位置，见下面的 ``indices``。
        "dispatched_questions": [f"q{i:02d}" for i in indices],
        "staged": dispatch_indices is not None,
        "sync_deadline_seconds": sync_deadline or None,
        # 2026-10-27 起这两道闸四个 runner 都认，不再只是 DSH 的；键名保留
        # ``dsh_`` 前缀会让读报告的人以为只对 DSH 生效，所以换成中性名，
        # 同时把旧键留着（既有报告的消费者不必跟着改）。
        "idle_stall_seconds": idle_stall or None,
        "inflight_stall_seconds": inflight_stall or None,
        "dsh_idle_stall_seconds": idle_stall or None,
        "dsh_approval_stall_seconds": approval_stall or None,
        "codex_plan_mode_questions": sorted(plan_mode_indices & set(indices)),
        "gold_harness": (config.GOLD_HARNESS
                         if config.is_gold_harness(config.GOLD_HARNESS)
                         and config.GOLD_HARNESS in harnesses else ""),
        "runners": {},
        "questions": {},
    }

    entries: dict[str, dict[str, Any]] = {}
    runnable: list[str] = []
    for harness in harnesses:
        script = config.BATCH_RUNNERS.get(harness)
        entry: dict[str, Any] = {"script": str(script) if script else "",
                                 "role": ("gold" if config.is_gold_harness(harness)
                                          else "evaluated"),
                                 "ok": False, "questions": {}}
        entries[harness] = entry
        report["runners"][harness] = entry
        if script is None or not Path(script).exists():
            entry["error"] = "跑批脚本不存在"
            continue
        entry["model_pin"] = config.model_pin_for(harness)
        runnable.append(harness)

    if not runnable:
        return _finish_batch(layout, report)

    for index in indices:
        group_started = time.time()

        if dry_run:
            for harness in runnable:
                shard = parts_dir / f"{harness}.q{index:02d}.shard.xlsx"
                command, _pinned = _runner_command(
                    python, config.BATCH_RUNNERS[harness], harness, query_xlsx, shard,
                    layout.traces / f"{harness}_runs", layout.artifacts / harness,
                    timeout, max_followups, only=index, idle_stall=idle_stall,
                    inflight_stall=inflight_stall,
                    approval_stall=approval_stall,
                    plan_mode=index in plan_mode_indices,
                )
                entries[harness]["questions"][f"q{index:02d}"] = {
                    "command": command, "skipped": True, "ok": True}
            report["questions"][f"q{index:02d}"] = {"dispatched_at": group_started}
            continue

        deadline = group_started + sync_deadline if sync_deadline else 0.0
        for harness, detail in _dispatch_group(
            {h: index for h in runnable},
            python=python, query_xlsx=query_xlsx, parts_dir=parts_dir,
            logs_dir=logs_dir, layout=layout, max_followups=max_followups,
            timeout=timeout, deadline_at=deadline, idle_stall=idle_stall,
            inflight_stall=inflight_stall,
            approval_stall=approval_stall,
            plan_mode_indices=plan_mode_indices,
        ).items():
            entries[harness]["questions"][f"q{index:02d}"] = detail

        group_seconds = round(time.time() - group_started, 1)
        report["questions"][f"q{index:02d}"] = {
            "dispatched_at": group_started,
            "group_seconds": group_seconds,
            "deadline": deadline or None,
        }
        ALOG.info(
            "batch", "单题组收口", question=index, group_seconds=group_seconds,
            harnesses=list(runnable),
            statuses={h: entries[h]["questions"].get(f"q{index:02d}", {}).get("exit_code")
                      for h in runnable},
        )

    if dry_run:
        for harness in runnable:
            entries[harness].update({
                "ok": True, "skipped": True,
                "trace_xlsx": str(layout.traces / f"{harness}-trace.xlsx"),
            })
        return _finish_batch(layout, report)

    return _finalize_shards(layout, report, entries, runnable, questions,
                            dispatched=indices)


# --------------------------------------------------------------------------
# Stage 1b: 补跑「没跑好」的格子
# --------------------------------------------------------------------------

#: ``状态`` 里出现这些字样就视为这一格没跑好。含 ``无进展``（DSH 空转看门狗给的
#: 状态）与 ``挂起``（澄清挂起）——两者都是「窗口没跑完」，不是「答得差」。
_BAD_STATUS_TOKENS = ("失败", "超时", "异常", "未完成", "挂起", "无进展",
                      "fail", "error", "timeout")

#: 最终输出短于这个字符数 = 这一格没有可评的东西。与 DSH runner 的
#: ``MIN_SUBSTANTIVE_CHARS`` 同值，两处的口径必须一致，否则同一份轨迹一边算跑好、
#: 一边算跑崩。
MIN_SUBSTANTIVE_CHARS = 200


def answer_admission(runlog: Mapping[str, Any]) -> tuple[bool, str]:
    """这一格有没有「可供评分」的最终答案。

    只判答案是否存在，不判答案好坏。超时但有 4k 字正文的运行仍然可评；
    超时且最终回复为空的运行不能进入绝对分均值——否则空答案会被 Judge
    按「未观察到」或「无可评内容」给出一组分，平台均值就混进了一个并不存在
    的作答。阈值与补跑判据共用 ``MIN_SUBSTANTIVE_CHARS``。
    """
    reply = str((runlog.get("final_output") or {}).get("reply") or "")
    chars = len(reply.strip())
    if chars >= MIN_SUBSTANTIVE_CHARS:
        return True, ""
    status = str(runlog.get("status") or "").strip()
    suffix = f"；运行状态「{status}」" if status else ""
    return False, (
        f"最终输出仅 {chars} 字（<{MIN_SUBSTANTIVE_CHARS}），无实质答案{suffix}"
    )


def _shard_usage(path: Path, harness: str, index: int) -> dict[str, float | None]:
    """读一份分片里该题的耗时与计费 token；读不出就给 ``None``（不阻断补跑）。

    补跑要并进效率分母的是「这一次**实际花掉**多少」，所以取的是这一格自己的
    计量列，不是把整个分片的合计摊过来——分片里只有这一题，两者恰好相等，
    但写成「这一格」才不会被将来的多题分片悄悄改错。
    """
    empty: dict[str, float | None] = {"latency_seconds": None, "billable_tokens": None}
    if not path.exists():
        return empty
    try:
        book = read_trace_workbook(path, harness)
    except Exception:
        return empty
    row = next((r for r in book.rows if r.index == index), None)
    if row is None and book.rows:
        row = book.rows[0]
    if row is None:
        return empty

    def _num(value: Any) -> float | None:
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    return {"latency_seconds": _num(row.latency_seconds),
            "billable_tokens": _num(row.billable_tokens_total
                                    if hasattr(row, "billable_tokens_total")
                                    else row.billable_tokens)}


def _archive_cell_events(layout: Layout, harness: str, index: int,
                         attempt: int) -> list[str]:
    """把该格上一次的原始事件流另存一份，再让重发覆盖它。

    重发走的是同一个 ``--run-dir``，runner 以 ``"w"`` 打开 ``qNN.jsonl``：不另存
    就等于用新证据抹掉旧证据，而「第一次为什么不行」正是重跑记录要回答的问题。
    留档名用 ``batchN`` 而不是 ``attemptN``——后者是 runner 在**同一次**执行内部
    做瞬时故障重试时的留档名，两套命名混在一起就分不清「网关抖了」和「整题重发」。
    """
    run_dir = layout.traces / f"{harness}_runs"
    saved: list[str] = []
    for ext in (".jsonl", ".meta.json", ".stderr.txt"):
        src = run_dir / f"q{index:02d}{ext}"
        if not src.exists():
            continue
        dst = run_dir / f"q{index:02d}.batch{attempt}{ext}"
        seq = 1
        while dst.exists():
            seq += 1
            dst = run_dir / f"q{index:02d}.batch{attempt}-{seq}{ext}"
        try:
            shutil.copy2(src, dst)
            saved.append(str(dst))
        except OSError:
            pass
    # 附件清单（只记名字与大小，不搬内容）。补采复用同一个产物目录，不落一份
    # 清单，「上一轮到底交了什么」就再也答不出来了——而"补采不能覆盖此前已完成
    # 的实质交付"这条判断，正需要它才能被复核。
    listing_root = layout.artifacts / harness / f"q{index:02d}"
    if listing_root.is_dir():
        entries: list[dict[str, Any]] = []
        for item in sorted(listing_root.rglob("*")):
            if not item.is_file():
                continue
            try:
                entries.append({"path": str(item.relative_to(listing_root)),
                                "size_bytes": item.stat().st_size})
            except OSError:
                continue
        target = run_dir / f"q{index:02d}.batch{attempt}.artifacts.json"
        seq = 1
        while target.exists():
            seq += 1
            target = run_dir / f"q{index:02d}.batch{attempt}-{seq}.artifacts.json"
        try:
            target.write_text(json.dumps(entries, ensure_ascii=False, indent=1),
                              encoding="utf-8")
            saved.append(str(target))
        except OSError:
            pass
    return saved


def _extra_usage(prev: Mapping[str, float | None],
                 window: float) -> tuple[dict[str, float | None], str]:
    """补跑多烧掉的耗时/token，以及耗时这个数的来源。

    ``measured``：旧分片里有「耗时」列，直接用它（那一格确实跑了这么久）；
    ``window``  ：读不出耗时。超时格按它用满的那个窗口估——那是这一格**确定**
                  花掉的下限，不是拍一个平均值。
    """
    latency = prev.get("latency_seconds")
    tokens = prev.get("billable_tokens")
    basis = "measured"
    if latency is None:
        latency = float(window) if window else 0.0
        basis = "window"
    return {"latency_seconds": latency, "billable_tokens": tokens}, basis


def _external_only(reasons: Mapping[str, str]) -> bool:
    """这一题的缺口是不是**全是**「外部原因，与平台作答无关」。

    两类都算：网关余额不足（充值类）与跑批环境/配置不可用（网关不认钉住的模型名）。
    单独抽出来是因为它有两处用处，而这两处必须判**同一个**口径：``repair_gaps``
    用它决定「补跑轮数已满也不拦」（外部条件恢复后要能自动捞回），``_repair_members``
    用它决定「别把同题跑好的那几家跟着重买一遍」。
    """
    return bool(reasons) and all(status_is_external_fault(why) for why in reasons.values())


def _gold_only(reasons: Mapping[str, str]) -> bool:
    """这一题的缺口是不是**只在 Gold 生成者**那一格（Claude）。

    被评测的三家已经在原窗口答完，重买一遍换不回可比——真正缺席的那家（Gold）
    照样是晚一截才回来。Gold 生成者偏偏是四个 runner 里最慢的那个，为一格 Gold
    把另外三家重跑一遍，代价是成倍的白烧（用户 2026-10-27 明确要求）。所以这种
    缺口**只补 Gold 那一格**。

    与 ``_external_only`` 分开：那一条说的是「这一格压根没走到模型」（余额/配置
    问题，不占补跑轮数）；这一条说的是「谁坏了」，Gold 失败是**真失败**，
    照旧占补跑轮数、照旧受 ``MAX_REPAIR_ROUNDS`` 约束。
    """
    return (config.GOLD_ENABLED and bool(reasons)
            and set(reasons) == {config.GOLD_HARNESS})


def _repair_members(index: int, gaps: Mapping[int, Mapping[str, str]],
                    runnable: Sequence[str], group_rerun: bool) -> dict[str, int]:
    """这一题要重发哪几家。

    ``group_rerun``（默认）把同题**所有**能跑的平台一起重发，包括本来跑好的那几家。
    只补坏的那一格，补回来的答案比同题另两家晚了几小时，而题面问的是「最新价」——
    洞补上了，这一组却不再可比。整题重发的代价只是那一题多跑几家，峰值并发仍等于
    一组的人数（见 ``_dispatch_group`` 的内存口径）。

    两类例外**不整题重发**，都只补坏掉的那几格：

      * ``_external_only``：缺口全是「外部原因」（余额不足 / 跑批配置不可用）。缺的
        那一格压根没走到模型，另几家已经在原窗口答完；把另几家再买一遍换不回可比——
        真正缺席的那家照样是晚几小时才回来——只是白烧三份预算。20261027 批实测：
        30 道余额题，每次补跑要重买 120 格。
      * ``_gold_only``：缺口只在 Gold 生成者那一格。Gold 是四个 runner 里最慢的，
        为它把三家被评测平台重跑一遍，就是拿最慢的那个去乘四倍。被评测平台里
        只要有一家坏了，仍然整题重发（那种情况下三家得落在同一条时间线上）。
    """
    reasons = gaps.get(index) or {}
    if group_rerun and not (_external_only(reasons) or _gold_only(reasons)):
        return {h: index for h in runnable}
    return {h: index for h in reasons if h in runnable}


def next_dispatches(prior: Any) -> int:
    """这一格再发一次之后，**累计**派发次数是多少（首发算 1 次）。

    ``prior`` 是该格在 ``batch_report.json`` 里已有的 ``rerun.cells`` 记录（没有
    就是 ``None``，说明这是首发之后的第一次补跑）。单独抽出来是因为"每平台每题
    最多 N 次机会"这条纪律**全靠这个计数器**：``attempts`` 字段记的是本次调用内的
    轮次，跨调用会从 1 重新数起，拿它当总次数会在第二次补跑时把 3 次读成 2 次，
    于是"跑满 3 次仍超时"这条 HardGate 永远不触发。
    """
    try:
        return int((prior or {}).get("dispatches") or 1) + 1
    except (TypeError, ValueError, AttributeError):
        return 2


def _merged_rows(layout: Layout) -> dict[tuple[str, int], TraceRow]:
    """从合并后的全量 trace 取 ``{(平台, 题号): 行}``。读不到就返回空表。

    补跑判据为什么**先**看它：顺序模式的老批次（20261009）**压根没有单题分片**，
    36 格全在 ``<Harness>-trace.xlsx`` 里。只按分片在不在判，会把一整批健康的
    老批次读成「36 格全缺」，``repair`` 于是会把已经评过分的格子重新跑一遍换掉——
    副作用比它想修的洞大得多，而且从输出上看不出来自己干了这件事。合并行是这批
    「到底产出了什么」的权威记录，分片只是它的来源之一。
    """
    out: dict[tuple[str, int], TraceRow] = {}
    for harness, path in find_trace_workbooks(layout.traces).items():
        try:
            book = read_trace_workbook(path, harness)
        except Exception:
            continue        # 老工作簿可能缺表；缺了就退回按分片判，不因此判全批不合格
        for row in book.rows:
            out[(harness, row.index)] = row
    return out


#: 「这一题的答案本来就不需要取数」的判据：题面自带全部素材、只要求换一种呈现形式。
#: 20261018 那批 q06（LEG-054「把下面这段合成财务摘要转成 Markdown 表格…」）是唯一一类：
#: ``expected_mode=Direct`` 且 ``task_type=文档交付``，四个 runner 都是 0 次工具调用——
#: 那是**正确行为**，不是轨迹缺口。两列必须同时看：单看 ``task_type``，V22-013
#: （文档交付但 Dynamic、要跨库找一季报纪要）会被一起放行，而它零取数就是真缺口。
_NO_RETRIEVAL_MODES = ("direct",)
_NO_RETRIEVAL_TASK_TYPES = ("文档交付",)


def _needs_no_retrieval(question: "Question | None") -> bool:
    """这一题的答案是否可以不取数就给出（题面自带素材的纯改写类任务）。"""
    if question is None:
        return False
    mode = str(getattr(question, "expected_mode", "") or "").strip().lower()
    kind = str(getattr(question, "task_type", "") or "").strip()
    return mode in _NO_RETRIEVAL_MODES and kind in _NO_RETRIEVAL_TASK_TYPES


def _trace_completeness(row: "TraceRow",
                        question: "Question | None" = None) -> list[str]:
    """这一格的轨迹采集完整吗？返回缺失说明（空 = 完整）。

    用户第 3 项要求的门禁：「确保每个问题执行后所需内容抓取完整，不完整时
    要体现出来」。``_cell_health`` 只看「有没有东西可评」（状态 + 输出长度），
    但**一题跑出 200 字、状态「完成」，轨迹却可能空了一片**——最典型的是三类：

      - 一次工具调用都没有：事实无从核验，正确性必然拿不到分（不是「答得差」，
        是「根本没去取数」）。**例外**见 ``_needs_no_retrieval``：题面自带素材的
        纯改写类任务（q06）零取数就是正确行为，报成缺口只会给每一家都挂一条
        假告警；
      - 有思考活动但思考轨迹为空：三平台的可比性建立在过程可见之上；
      - 工具调用数 >0 但逐次明细行缺失：汇总说调了 8 次，明细一条没有，
        审计链断在这里。

    这些**返回的是说明而不是布尔**，让调用方决定是补跑（repair）还是只在报告里
    披露——两者的区别是「能不能重跑修好」：工具没调是真结果，重跑也未必调，
    所以它更适合披露而非补跑。补跑判据仍由 ``_cell_health`` 单独决定。
    """
    gaps: list[str] = []
    status = (row.status or "").strip()
    # 只对「自称跑完了」的格子查完整性：失败/超时的格子缺东西是正常的，
    # 它们该由 _cell_health 直接判不合格，不需要这里再补一句。
    if status and (any(t in status.lower() for t in _BAD_STATUS_TOKENS)
                   or not status_is_ok(status)):
        return gaps

    declared = row.tool_call_count
    detail_rows = len(row.tool_calls or [])
    if declared is not None and declared > 0 and detail_rows == 0:
        gaps.append(
            f"汇总记 {int(declared)} 次工具调用，但「工具调用明细」一行都没有——"
            "逐次入参/返回缺失，审计链断开"
        )
    if (row.tool_call_count == 0 and (row.reasoning_block_count or 0) > 0
            and not _needs_no_retrieval(question)):
        # 「父会话零工具」与「根本没去取数」是两件事，要分开：把活整个派给子 Agent
        # 的格子（Codex 底座 + 计划模式就是这么跑的：20261027-181834 q01 父会话
        # 工具调用明细 0 行、子Agent工具调用明细 21 行），父会话本来就不会直接调用
        # 任何工具。按老口径报「根本没去取数」是指控错了对象——事实有来源，只是
        # 来源在子 Agent 那一层。子 Agent 也没有工具调用时才真的是零取数。
        if (row.subagent_tool_calls or 0) <= 0:
            gaps.append("有思考活动但一次工具调用都没有——事实无来源，正确性无从核验")
    if (row.reasoning_block_count or 0) > 0 and not str(row.reasoning_chars or "").strip():
        gaps.append("有思考块但「思考字符数」为空——过程轨迹采集不完整")

    # 文本被 clip 到 32000 就看不全了；如实标出来，别让读者以为那就是全文。
    for label, text in (
        ("最终输出", row.final_output),
        ("思考轨迹", getattr(row, "reasoning_text", "") or ""),
    ):
        if isinstance(text, str) and "…[已截断]" in text:
            gaps.append(f"{label}超过单元格上限被截断，Excel 里不是全文（原始事件流才是）")
    return gaps


#: ``_cell_health`` 判「这份分片在格式层面就打不开」时的返回值前缀。补跑要把这种情况
#: 与「分片压根不在」看成一件事：两者都**没有可评的数据**，只按 ``shard.exists()``
#: 判会把一份半截的工作簿当成「这格已经跑好了」而跳过，轨迹里就静悄悄少一行。
UNREADABLE_PREFIX = "分片读不出"


#: 这些状态说明**窗口用完了**，不等于模型什么都没交。与「失败/异常」分开处置：
#: 前者是「时间到了」，后者是「跑挂了」。只有前者允许按现状收口。
_TIMEOUT_STATUS_TOKENS = ("超时", "timeout", "终止", "killed", "无进展", "空转")


def _artifact_dir_listing(artifact_dir: Path | None) -> list[str]:
    """``02_artifacts/<家>/qNN/`` 里实际存在的交付件。

    补跑的产物来源，理由见 :func:`_salvage_reason`。目录只由 ``collect_artifacts``
    写过，所以「目录里有文件」＝这一格确实交过东西，不是工作目录里的预置件。
    """
    if artifact_dir is None:
        return []
    root = Path(artifact_dir)
    if not root.is_dir():
        return []
    try:
        return [str(p) for p in sorted(root.rglob("*")) if p.is_file()]
    except OSError:
        return []


def _salvage_reason(row: "TraceRow", question: "Question | None",
                    artifact_dir: Path | None = None) -> str:
    """超时/被终止的格子能不能照样进后续评测？返回说明，空串 = 不能。

    判据只看「够不够评分」，不看答得好不好——那是评委的活：

      * 最终输出达到 ``MIN_SUBSTANTIVE_CHARS``（与各 runner 的
        ``MIN_SUBSTANTIVE_CHARS`` 同值，两处口径必须一致，否则同一份轨迹一边
        算跑好、一边算跑崩）。**量的是模型写的正文**：runner 往单元格末尾追加的
        ``【产物文件】`` 清单不算，正文为空时那一块照样近千字，把「982 字、9 个
        交付件」读成产物完整、按现状收口——20261106-220903 q01 OpenClaw-Codex
        的现场，那一格 0 token、0 工具调用、一个字都没写。
      * 题目要求交付文件时，至少有一个产物路径。产物可以是这一格**更早那次**
        派发留下的：整题重发沿用同一个工作目录，重发那次按自己的 ``t0`` 收产物，
        上次交的文件就落在 ``02_artifacts/<家>/qNN/`` 里而没进新的工作簿行——
        ``artifact_dir`` 就是给这种情况兜底的目录清单。

    为什么需要这条：runner 的超时是**它自己**收的口——进程被自己停掉，随后照样
    把这一题写进工作簿，已产出的文件和成稿也都在盘上（实测 20261017 批 DSH q04
    超时，最终输出 5539 字、交付件 12 个）。这种格子再花一个窗口重发一遍，只是
    把同一个答案再买一次，还把它从同题的共同时间线上拽走。
    """
    chars = len(DG.strip_artifact_block(row.final_output or ""))
    if chars < MIN_SUBSTANTIVE_CHARS:
        return ""
    artifacts = row.artifacts or []
    if not artifacts:
        artifacts = _artifact_dir_listing(artifact_dir)
    if question is not None and getattr(question, "artifact_required", False) and not artifacts:
        return ""
    detail = f"{chars} 字"
    if artifacts:
        detail += f"、{len(artifacts)} 个交付件"
    return f"产物完整（{detail}）"


def _cell_health(
    path: Path, harness: str, index: int,
    merged_row: "TraceRow | None" = None,
    question: "Question | None" = None,
    artifact_dir: Path | None = None,
) -> tuple[bool, str]:
    """单个分片算不算「跑好了」。返回 ``(是否合格, 原因)``。

    只判**这一格有没有东西可评**：分片在不在、有没有对应行、状态是不是失败态、
    最终输出有没有实质长度。答案好不好是评委的活，这里一律不看——否则补跑判据
    和评分口径耦在一起，补不补某格就变成了「我喜不喜欢它的答案」。

    ``merged_row`` 是这一格在**合并后全量 trace** 里的那一行（顺序批唯一的落点）。
    给了就先按它判，理由见 ``_merged_rows()``。

    ``artifact_dir`` 是这一格的产物目录（``02_artifacts/<家>/qNN/``），只在
    「行里没登记产物、但题目要求交付文件」时当兜底清单用，见 ``_salvage_reason``。
    """
    if merged_row is not None:
        # 合并工作簿是这批「到底产出了什么」的权威记录：有行就按行的状态判，
        # 分片在不在与它无关（顺序批压根没有分片）。
        row = merged_row
    else:
        if not path.exists():
            return False, "分片缺失（进程被打死，没写出工作簿）"
        try:
            book = read_trace_workbook(path, harness)
        except Exception as exc:
            return False, f"{UNREADABLE_PREFIX}：{exc}"
        row = next((r for r in book.rows if r.index == index), None)
        if row is None:
            row = book.rows[0] if book.rows else None
        if row is None:
            return False, "分片里没有数据行"
    status = (row.status or "").strip()
    if status_is_deferred(status):
        # 外部资源不可用（网关余额不足 / 凭证失效）**不是作答失败**：这一格压根没被模型
        # 碰过（正文为空、token 全 0），拿它当「这个平台答不出来」既误伤平台，
        # 又会在补跑轮数用尽后被封顶 HardGate 记成 0 分。补跑照发（原因里说清
        # 是哪一类），但不进失败口径。
        return False, f"状态「{status}」（外部资源不可用，非作答失败）；充值后必须补跑"
    if status_is_config_fault(status):
        # 跑批环境/配置不可用（网关不认钉住的模型名、鉴权失败等）**不是作答失败**：
        # 这一格压根没被模型碰过（正文为空、token 全 0）。拿它当「这个平台答不出来」
        # 既误伤平台，又会在补跑轮数用尽后被封顶 HardGate 记成 0 分；补跑照发
        # （原因里说清是哪一类）。20261027-130211 实测：钉错的模型名让 Claude 这一格
        # 5 秒即失败，却把同题另外三家一起拖进重发。
        return False, f"状态「{status}」（跑批环境/配置问题，非作答失败）；修好后必须补跑"
    if status and (any(t in status.lower() for t in _BAD_STATUS_TOKENS)
                   or not status_is_ok(status)):
        # 超时 ≠ 不可评：窗口用完时模型往往已经把成稿交出来了。能评分就按现状
        # 收口，别再用一整个窗口重买同一个答案（理由见 ``_salvage_reason``）。
        if any(token in status.lower() for token in _TIMEOUT_STATUS_TOKENS):
            salvage = _salvage_reason(row, question, artifact_dir)
            if salvage:
                return True, f"状态「{status}」，但{salvage}——按现状收口，不重跑"
            chars = len(DG.strip_artifact_block(row.final_output or ""))
            if chars >= MIN_SUBSTANTIVE_CHARS:
                # 有正文但缺交付件：不是「没东西」，是「该交的没交」。判据要说清是哪一半。
                need = getattr(question, "artifact_required", False) if question else False
                if need:
                    return False, (f"状态「{status}」；{chars} 字正文但题目要求交付文件，"
                                   f"轨迹里一个产物都没有")
        return False, f"状态「{status}」"
    chars = len(DG.strip_artifact_block(row.final_output or ""))
    if chars < MIN_SUBSTANTIVE_CHARS:
        return False, f"最终输出仅 {chars} 字（<{MIN_SUBSTANTIVE_CHARS}）"
    return True, status or "无状态标注"


def repair_gaps(
    layout: Layout,
    questions: Sequence[Question],
    *,
    harnesses: Sequence[str] = config.HARNESSES,
    timeout: int = config.TRACE_TIMEOUT_SECONDS,
    max_followups: int = 2,
    python: str = sys.executable,
    sync_deadline: int = SYNC_DEADLINE_SECONDS,
    idle_stall: int = IDLE_STALL_SECONDS,
    inflight_stall: int = INFLIGHT_STALL_SECONDS,
    approval_stall: int = APPROVAL_STALL_SECONDS,
    redo_failed: bool = True,
    group_rerun: bool = True,
    force_indices: Sequence[int] = (),
    force_reason: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    """只补「没跑好」的格子：组内照旧并发、组间串行，补完重新合并并重新量偏差。

    为什么还要并发而不是挨个补：同步派发要保证的是「同一道题三家在同一个市场状态
    下作答」。一格一格串行补，每格差几分钟到十几分钟，补出来的窗口反而比原始批更
    不齐。这里一个题号一组、组内几家同时发，跨题串行——**峰值并发恒等于这一组里的
    runner 数**（默认 4 家，与原始同步批一致），不会因为补跑额外压一次内存
    （历史批次里 q03 / DSH q02
    就是三家并发时物理内存见底被打死的，见 ``_dispatch_group``）。

    ``redo_failed`` 决定判据宽严：False 只补分片缺失的格子；True（默认）连
    「有分片但状态是失败/空转/无实质回答」的也补——那种格子留下来只会让评委
    对着一段被截断的过程打分。**超时不在其中**：只要产物足以评分就按现状收口，
    见 ``_salvage_reason``。

    ``group_rerun``（默认 True）决定重发范围：整题重发把同题所有平台一起再跑一遍，
    只补坏了的那几家会让补回来的答案落在另一条时间线上（见 ``_repair_members``）。

    ``force_indices`` 是**点名重发**：给到的题号（1-based）不管这一格健不健康都重发
    一轮，用于「判据/口径改了、原来的结果对这家不公平」的场景——例如 Codex 停在
    计划上被当成有效作答，判据修正后这三题必须重跑。这类格子的触发方不是平台自己，
    所以按**豁免**记账（``rerun.cells[*].penalty_exempt``，理由取 ``force_reason``），
    并且**不受补跑轮数上限约束**（上限是防自动补跑无限循环的，不该拦住人点名的重跑）。

    被补掉的旧明细不删，挂在 ``superseded`` 里，谁想看第一次是怎么死的可以翻。
    """
    parts_dir, logs_dir = _sync_paths(layout)
    # 与原始批同一条 Dynamic 判据：补跑的格子必须和同题另两家用同一种执行方式，
    # 否则补出来的 Codex 结果带计划前缀、原始两家的不带，就不是同题可比了。
    plan_mode_indices = frozenset(
        i for i, q in enumerate(questions, start=1)
        if str(q.expected_mode or "").strip().lower() == "dynamic"
    )
    # 冻结的题集优先：补跑用的必须是**这一批当初真正发出去的那份**题面。
    # 测试集后来被人改过一个字，补出来的格子就和同题另两家不是同一道题了，
    # 而这种错位在工作簿里完全看不出来（序号、题号都对得上）。
    query_xlsx = layout.traces / "query_testset.xlsx"
    if not query_xlsx.exists():
        query_xlsx = write_query_workbook(questions, query_xlsx)

    report_path = layout.traces / "batch_report.json"
    report: dict[str, Any] = {}
    if report_path.exists():
        try:
            loaded = json.loads(report_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                report = loaded
        except ValueError:
            report = {}
    report.setdefault("runners", {})
    report.setdefault("questions", {})
    # 补跑轮次是**跨调用**累计的：``repair`` 可能被分几次手工执行，
    # 只看这一次的 ``gaps`` 会让「最多补一轮」形同虚设。
    _prior_repair = report.get("repair")
    _prior_repair = _prior_repair if isinstance(_prior_repair, dict) else {}
    prior_rounds = int(_prior_repair.get("rounds") or 0)
    if not prior_rounds and (report.get("rerun") or {}).get("cells"):
        # 老批次（本字段上线前）没有 rounds，但有重跑记录 —— 视为已补过一轮。
        prior_rounds = 1

    runnable: list[str] = []
    entries: dict[str, dict[str, Any]] = {}
    for harness in harnesses:
        script = config.BATCH_RUNNERS.get(harness)
        if script is None or not Path(script).exists():
            continue
        runnable.append(harness)
        entry = report["runners"].setdefault(
            harness, {"script": str(script),
                      "role": ("gold" if config.is_gold_harness(harness)
                               else "evaluated"),
                      "ok": False, "questions": {}})
        entry.setdefault("questions", {})
        entries[harness] = entry

    force_set = {int(i) for i in (force_indices or ())}
    force_label = (force_reason or "").strip() or "点名重发（判据/口径修正后必须重跑）"
    if force_set:
        print(f"  点名重发 q{sorted(f'{i:02d}' for i in force_set)}（{force_label}）："
              "不看健康判据、整题重发，并按豁免记账（不计重跑扣分）")

    gaps: dict[int, dict[str, str]] = {}
    health: dict[str, str] = {}
    healthy: dict[str, bool] = {}
    usages: dict[tuple[str, int], dict[str, float | None]] = {}
    total = 0
    merged = _merged_rows(layout)
    by_index = {q.seq_in_round: q for q in questions}
    for harness in runnable:
        for index in range(1, len(questions) + 1):
            total += 1
            shard = parts_dir / f"{harness}.q{index:02d}.shard.xlsx"
            row = merged.get((harness, index))
            question = by_index.get(index)
            ok, why = _cell_health(
                shard, harness, index, row, question,
                layout.artifacts / harness / f"q{index:02d}")
            health[f"{harness}.q{index:02d}"] = why
            healthy[f"{harness}.q{index:02d}"] = ok
            usages[(harness, index)] = _shard_usage(shard, harness, index)
            if ok and index not in force_set:
                continue
            # ``--missing-only`` 只补「这条记录压根不存在」的格子。判据要同时看合并行
            # 和分片——只看分片的话，顺序批的 12 格失败态会被当成缺失一起重跑，
            # 那个开关就没起作用了。读不出的分片也算「压根不存在」：半截的工作簿
            # 与没有工作簿一样没有可评的数据（见 ``UNREADABLE_PREFIX``）。
            record_absent = row is None and (
                not shard.exists() or why.startswith(UNREADABLE_PREFIX))
            if index in force_set:
                # 点名重发不看这条判据：这一格现在多半是「好的」，只是**判据/口径改了**
                # （Codex 停在计划上曾经被当成有效作答），必须整题再跑一遍。
                gaps.setdefault(index, {})[harness] = (
                    why if not ok else f"点名重发（{force_label}）")
            elif redo_failed or record_absent:
                gaps.setdefault(index, {})[harness] = why

    report["repair"] = {
        "cells_checked": total,
        "cells_bad": sum(len(v) for v in gaps.values()),
        # 外部资源不可用（网关余额不足）的格子单列：它们要补跑，但不该被读成
        # 「这些格子答不出来」。判据见 ``_cell_health`` 的 deferred 分支。
        "deferred": {
            f"q{index:02d}": sorted(h for h, why in reasons.items()
                                    if status_is_deferred(why))
            for index, reasons in sorted(gaps.items())
            if any(status_is_deferred(why) for why in reasons.values())
        },
        # 与 deferred 分开记：余额恢复要充值，配置问题要改配置，两者都不是平台失败。
        "config_fault": {
            f"q{index:02d}": sorted(h for h, why in reasons.items()
                                    if status_is_config_fault(why))
            for index, reasons in sorted(gaps.items())
            if any(status_is_config_fault(why) for why in reasons.values())
        },
        "redo_failed": redo_failed,
        "scope": "group" if group_rerun else "cell",
        # 点名重发留痕：谁被点名、按什么理由豁免。没有它，事后看到
        # ``rerun_count`` 比别处多一轮会说不清是自动补跑还是人点的。
        "forced": {f"q{i:02d}": force_label for i in sorted(force_set)},
        "idle_stall_seconds": idle_stall or None,
        "inflight_stall_seconds": inflight_stall or None,
        "dsh_idle_stall_seconds": idle_stall or None,
        "dsh_approval_stall_seconds": approval_stall or None,
        "sync_deadline_seconds": sync_deadline or None,
        "plan": {f"q{index:02d}": gaps[index] for index in sorted(gaps)},
        "health": health,
        "rounds": prior_rounds,
        "max_rounds": config.MAX_REPAIR_ROUNDS,
    }
    report.setdefault("rerun", {})
    report["rerun"].setdefault("cells", {})
    report["rerun"].setdefault("groups", {})
    report["rerun"]["approved"] = config.RERUN_RECOVERY_CREDIT_APPROVED

    if not gaps:
        print("  没有需要补的格子（分片齐全，或超时但产物足以评分）；"
              "不重新合并、不改写批报告")
        return report

    # 硬上限：补跑轮数是跨调用累计的（见上面的 prior_rounds）。
    # dry-run 仍把计划打出来给人看，但不冒充「还能再补」。
    # 外部资源不可用的格子（网关余额不足 / 凭证失效）**不占补跑轮数**：它们一次都没走到
    # 模型，记账时不该和「跑满次数仍答不出来」的格子记在一个账本上。只在这一轮的
    # 缺口**全是**这类格子时破例，免得轮数上限被整体架空。
    deferred_only = bool(gaps) and all(_external_only(r) for r in gaps.values())
    # 点名重发**不受轮数上限约束**：上限防的是「自动补跑无限循环」，而点名重发是
    # 人在改了判据/口径之后要求重跑的那一次。用它拦住只会逼人去临时改配置。
    if prior_rounds >= config.MAX_REPAIR_ROUNDS and not deferred_only and not force_set:
        report["repair"]["skipped_reason"] = "max_repair_rounds"
        print(f"  补跑已达上限（{prior_rounds}/{config.MAX_REPAIR_ROUNDS} 轮），"
              "本次不重发；仍不合格的格子如实留在报告里")
        if not dry_run:
            return report
    if prior_rounds >= config.MAX_REPAIR_ROUNDS:
        why = ("本轮缺口全是「外部原因」（网关余额不足 / 跑批配置不可用）——"
               "这类格子一次都没走到模型" if deferred_only
               else f"本轮是点名重发（{force_label}）")
        print(f"  补跑已达上限（{prior_rounds}/{config.MAX_REPAIR_ROUNDS} 轮），但{why} → 破例照发")

    if dry_run:
        # dry-run 到计划为止：不派发、不合并、不落 ``batch_report.json``。
        # 后两件事在批还在跑的时候做，会踩到正被父进程持有的同名文件，
        # 合出来的工作簿还是缺格的半成品——看着像成品，最坏。
        for index in sorted(gaps):
            members = _repair_members(index, gaps, runnable, group_rerun)
            for harness in members:
                shard = parts_dir / f"{harness}.q{index:02d}.shard.xlsx"
                # 预览里的预算要和真实派发算同一个式子，否则计划看着 1800、
                # 发出去的是 900，dry-run 就白做了。
                budget = timeout
                if sync_deadline:
                    # 与 ``_dispatch_group`` 的真实派发算同一个式子：统一截止启用时
                    # 预算取「距截止还剩多久」。``timeout`` 为 0（不限墙钟）时不能拿
                    # 它去 min——那会把预览里的 --timeout 印成 MIN_BUDGET_SECONDS，
                    # 计划看着像设了 120 秒的窗口，发出去的却是截止线剩下的时间。
                    budget = max(MIN_BUDGET_SECONDS,
                                 min(timeout, sync_deadline) if timeout else sync_deadline)
                command, _pinned = _runner_command(
                    python, config.BATCH_RUNNERS[harness], harness, query_xlsx, shard,
                    layout.traces / f"{harness}_runs", layout.artifacts / harness,
                    budget, max_followups, only=index, idle_stall=idle_stall,
                    inflight_stall=inflight_stall,
                    approval_stall=approval_stall,
                    plan_mode=index in plan_mode_indices,
                )
                report["repair"].setdefault("dry_run_commands", {})[
                    f"{harness}.q{index:02d}"] = command
        return report

    refilled: list[tuple[str, int]] = []
    # 补跑**过**的格子（不管补好没补好）。对齐度要打标签的是「这一格是晚于原始批发出去的」
    # 这个事实，与它补完是不是成功无关。先前只把转好的算进来，实测就漏报了：20261010 的
    # 某题补跑后仍是「超时」，于是它的派发时刻被当成原始批的一部分进了
    # headline，把 ``max_spread_seconds`` 报成 5940 秒——那是拿补跑的延迟去指控同步模式没对齐。
    redispatched: list[tuple[str, int]] = []
    still_bad: dict[str, str] = {}
    round_no = prior_rounds + 1
    report["repair"]["rounds"] = round_no
    rerun_dir = parts_dir / "rerun"
    attempts_by_question: dict[int, int] = {}
    rerun_cells: dict[str, dict[str, Any]] = {}

    for index in sorted(gaps):
        question = by_index.get(index)
        members = _repair_members(index, gaps, runnable, group_rerun)
        if not members:
            continue
        attempt = attempts_by_question.get(index, 0) + 1
        attempts_by_question[index] = attempt
        stage = rerun_dir / f"q{index:02d}.a{attempt}"
        stage.mkdir(parents=True, exist_ok=True)

        triggered = "、".join(f"{h}：{gaps[index][h]}" for h in sorted(gaps[index]))
        if _external_only(gaps[index]):
            scope_label = "external_cell"
            scope = (f"只补 {len(members)} 格"
                     "（缺口是外部原因：余额/配置不可用，同题跑好的几家不重买）")
        elif _gold_only(gaps[index]):
            scope_label = "gold_cell"
            scope = (f"只补 {len(members)} 格"
                     "（缺口只在 Gold 生成者那一格，被评测的三家不重买）")
        elif group_rerun:
            scope_label = "group"
            scope = f"整题重发 {len(members)} 家（{'、'.join(sorted(members))}）"
        else:
            scope_label = "cell"
            scope = f"只补 {len(members)} 格"
        print(f"[补跑 q{index:02d}] 触发格：{triggered}；{scope}")

        archived = {h: _archive_cell_events(layout, h, index, attempt) for h in members}

        group_started = time.time()
        deadline = group_started + sync_deadline if sync_deadline else 0.0
        detail = _dispatch_group(
            members, python=python, query_xlsx=query_xlsx, parts_dir=parts_dir,
            logs_dir=logs_dir, layout=layout, max_followups=max_followups,
            timeout=timeout, deadline_at=deadline, idle_stall=idle_stall,
            inflight_stall=inflight_stall,
            approval_stall=approval_stall,
            plan_mode_indices=plan_mode_indices,
            shard_dir=stage, log_suffix=f".a{attempt}",
        )

        for harness in members:
            key = f"q{index:02d}"
            row = dict(detail.get(harness) or {})
            previous = entries[harness]["questions"].get(key)
            if previous is not None:
                row["superseded"] = previous
            row["rerun_attempt"] = attempt
            if archived.get(harness):
                row["archived_events"] = archived[harness]

            staged = stage / f"{harness}.q{index:02d}.shard.xlsx"
            canonical = parts_dir / f"{harness}.q{index:02d}.shard.xlsx"
            # 复检**只按新分片判**：合并工作簿此刻还是补跑前的旧表（要到
            # ``_finalize_shards`` 才重 merge），拿旧行来判会永远判不合格。
            ok, why = _cell_health(
                staged, harness, index, None, question,
                layout.artifacts / harness / f"q{index:02d}")
            was_healthy = healthy.get(f"{harness}.{key}", False)

            # 整题重发会连着本来跑好的那几家一起再跑一遍。它要是这一次没产出可用
            # 结果，就退回原分片——重发的目的是修洞，不是拿好格子去赌。
            if ok and staged.exists():
                shutil.copy2(staged, canonical)
                action = "promoted"
            elif was_healthy:
                action = "kept_original"
            elif staged.exists():
                shutil.copy2(staged, canonical)
                action = "still_bad"
            else:
                action = "no_output"

            row["recheck"] = why
            row["action"] = action
            row["staged_shard"] = str(staged)
            entries[harness]["questions"][key] = row
            redispatched.append((harness, index))

            first_usage = usages.get((harness, index)) or {}
            new_usage = _shard_usage(canonical, harness, index)
            # 谁被「白跑」了，就记谁的耗时：
            #   * 补跑可用（promoted）→ 白跑的是首次那一趟；
            #   * 退回原结果（kept_original）→ 白跑的是**这次重发**，首次那趟本来就
            #     是正式记录，把它算进额外成本等于给跑好的平台凭空记一笔浪费。
            if action == "kept_original":
                # 注意读的是**旁路暂存**里的那一趟，不是已回退的正式分片。
                wasted = _shard_usage(staged, harness, index)
            else:
                wasted = first_usage
            extra, basis = _extra_usage(wasted, sync_deadline or timeout)
            # 「这一格一共发过几次」。原值是 1（首发），每补一次 +1，**跨调用累计**：
            # ``report["rerun"]["cells"]`` 是持久在 ``batch_report.json`` 里的事实，
            # 上一次补跑留下的计数就是这一次的起点。没有这一列就无法回答
            # "这一格到底跑满了几次"，而"跑满 3 次仍超时"正是新 HardGate 的触发条件
            # ——从 ``rerun_count``（本次调用内的轮次）反推是算不出来的。
            dispatches = next_dispatches(report["rerun"]["cells"].get(f"{harness}.{key}"))
            # 整题重发会连着本来跑好的那几家一起再发一遍，但**扣分只算真的坏过的那一家**：
            # ``triggered`` 记的就是「这一格是不是这次补跑的触发方」。同题跑好的平台只是
            # 陪着重发一趟，恢复信用照旧记 N/A（本轮落到 Judge 代理），不该因为别人坏了
            # 被扣一次「补跑信用」。审计上这不是静默：``rerun.groups[qNN].dispatched``
            # 记着整组发过谁，这里只区分「谁该扣分」。
            # ``penalty_exempt`` 是更硬的一类：缺口由外部原因（网关余额不足 / 上游 token
            # 失效）造成，与平台作答能力无关，**一次都没走到模型**，因此连触发方也不扣。
            # 跨调用继承：上一次补跑记下的豁免在这一轮继续有效（token 好了以后补回来的
            # 那一格，扣分理由仍是「当初为什么坏」，不能因为补成功就改写成平台的账）。
            prior_cell = report["rerun"]["cells"].get(f"{harness}.{key}") or {}
            triggered = harness in gaps[index]
            # 点名重发与外部原因同级豁免：触发方不是平台自己——是我们改了判据之后
            # 要求它重答一遍，不该记成「它坏过」。
            forced = index in force_set
            exempt = (bool(prior_cell.get("penalty_exempt"))
                      or status_is_external_fault(gaps[index].get(harness, ""))
                      or forced)
            exempt_reason = str(prior_cell.get("penalty_exempt_reason") or "")
            if forced:
                exempt_reason = (f"{force_label}：本次重跑由判据/口径修正触发，"
                                 "非平台失败，不计重跑扣分")
            elif exempt and not exempt_reason:
                exempt_reason = "缺口由外部原因造成（网关余额/额度或上游 token 失效），不计重跑扣分"
            rerun_cells[f"{harness}.{key}"] = {
                "harness": harness,
                "task_id": str(getattr(question, "task_id", "") or ""),
                "index": index,
                "rerun_count": attempt,
                "attempts": attempt + 1,
                "dispatches": dispatches,
                "round": round_no,
                "recovered": action == "promoted",
                "action": action,
                "final_state": why,
                "triggered": triggered,
                "forced": forced,
                "penalty_exempt": exempt,
                "penalty_exempt_reason": exempt_reason,
                "first_reason": gaps[index].get(harness, ""),
                "first_health": health.get(f"{harness}.{key}", ""),
                "first_latency_seconds": first_usage.get("latency_seconds"),
                "final_latency_seconds": new_usage.get("latency_seconds"),
                "extra_seconds": round(float(extra.get("latency_seconds") or 0.0), 1),
                "extra_billable_tokens": extra.get("billable_tokens"),
                "extra_seconds_basis": basis,
                "group_with": sorted(members),
                "window_seconds": sync_deadline or timeout,
                "archived_events": archived.get(harness, []),
            }

            if action == "promoted":
                if harness in gaps[index]:
                    refilled.append((harness, index))
                print(f"  → {harness} q{index:02d} 补跑后可用（{why}）")
            elif action == "kept_original":
                print(f"  ↺ {harness} q{index:02d} 补跑未产出可用结果，保留原分片（{why}）")
            else:
                still_bad[f"{harness}.{key}"] = why
                print(f"  ✗ {harness} q{index:02d} 补跑后仍不合格：{why}")

        report["rerun"]["groups"][f"q{index:02d}"] = {
            "round": round_no,
            "attempt": attempt,
            "triggered_by": dict(gaps[index]),
            "dispatched": sorted(members),
            "window_seconds": sync_deadline or timeout,
            "scope": scope_label,
            "staged_dir": str(stage),
        }

    # 合并而不是覆盖：``repair`` 可以被跑第二次（补一轮没补好的）。直接赋值会把
    # 上一轮的重跑记录抹掉，而 Layer 2 的恢复信用是按「一共补了几次」算的——
    # 丢了历史就等于把补了两次的格子记成一次。同一个格子再来一次时后写的覆盖先写的。
    report["rerun"]["cells"].update(rerun_cells)
    report["repair"]["refilled"] = [f"{h}.q{i:02d}" for h, i in refilled]
    report["repair"]["redispatched"] = [f"{h}.q{i:02d}" for h, i in redispatched]
    report["repair"]["still_bad"] = still_bad
    print(f"  补跑收口（第 {round_no}/{config.MAX_REPAIR_ROUNDS} 轮）："
          f"{len(refilled)} 格转好，{len(still_bad)} 格仍不合格；"
          f"重发 {len(redispatched)} 格（范围 {report['repair']['scope']}）")
    return _finalize_shards(layout, report, entries, runnable, questions, redispatched)


# --------------------------------------------------------------------------
# Stage 2: compile
# --------------------------------------------------------------------------

def compile_assets(
    layout: Layout, questions: Sequence[Question]
) -> tuple[dict[str, TaskBundle], dict[str, Any]]:
    """Compile the rubrics and stamp the contract with this batch's id.

    The frozen engine gates correctness/coverage/evidence on
    ``runlog.batch_id == policy.batch_id`` and returns
    ``BATCH_CONTRACT_MISMATCH`` otherwise.  The compiled contract is therefore
    stamped with the same batch id the runlogs carry, which is what keeps those
    three dimensions scoreable.
    """
    bundles, contract = compile_all(questions)
    contract["batch_id"] = layout.batch_id
    stamp = write_bundles(bundles, contract, layout.compile_dir)
    # Layer 2 的执行前过程合同（§12.1）。与评分合同同一批冻结、同一个目录落盘：
    # 它决定 T/P/V/R 能不能出分，所以必须和本批的 rubric 一起被看到、一起被复现。
    # ``asset`` 只是给合同留一句"出处"：多份题集合并时逐份写上，读者才知道这份
    # 合同是从哪几本书编出来的。
    process = PC.build_contract(
        questions, asset="、".join(p.name for p in config.TEST_SET_XLSX_LIST))
    process["batch_id"] = layout.batch_id
    PC.write_contract(process, layout.compile_dir)
    summary = {
        "batch_id": contract["batch_id"],
        "bundles": stamp.get("bundle_count", len(bundles)),
        "task_specs": len(contract["task_specs"]),
        "asset_root": str(layout.compile_dir / "asset_root"),
        "process_contract_scoring_ready": process["summary"]["scoring_ready"],
        "process_contract_blocked_by": process["summary"]["blocked_by_item"],
    }
    (layout.compile_dir / "compile_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return bundles, contract


# --------------------------------------------------------------------------
# Stage 3: evaluate
# --------------------------------------------------------------------------

def _load_traces(
    layout: Layout, questions: dict[str, Question], harnesses: Sequence[str]
) -> tuple[list[dict[str, Any]], list[str]]:
    runlogs: list[dict[str, Any]] = []
    problems: list[str] = []
    found = find_trace_workbooks(layout.traces)
    ordered = [q for q in questions.values()]

    for harness in harnesses:
        workbook = found.get(harness)
        if workbook is None:
            problems.append(f"{harness}: 未找到 trace 工作簿（{layout.traces}）")
            continue
        trace = read_trace_workbook(workbook, harness)
        matched = match_questions(trace.rows, ordered)
        if not matched:
            problems.append(f"{harness}: {workbook.name} 未匹配到任何题目")
            continue
        matched_count = 0
        for row in trace.rows:
            question = matched.get(row.index)
            if question is None:
                continue
            matched_count += 1
            runlog = build_runlog(
                row, question,
                harness=harness,
                batch_id=layout.batch_id,
                # The cut-off is when this run ended, which is the latest
                # information the run could legitimately have seen.
                batch_as_of=row.ended_at or "",
                time_confounded=False,
                # 产物目录按**题**切（``02_artifacts/<家>/qNN/``），不是按家：附件
                # 清单 ``qNN.batchN.artifacts.json`` 里的路径是相对**题目录**记的
                # （见 ``_archive_cell_events``），拿家目录去拼会把
                # ``files/report/x.md`` 解析到不存在的 ``<家>/files/report/x.md``，
                # 于是重算 runlog 时交付件全变 ``exists=False``，还与工作簿里那条
                # 同路径的条目去不了重（20261106-220903 DSH q03 / OpenClaw q03 现场）。
                artifact_dir=layout.artifacts / harness / f"q{row.index:02d}",
            )
            # ``source_trace`` is the raw per-run event file, which the evidence
            # register cannot cite: it names a sheet to look in, and a sheet only
            # exists in the workbook this row was read from.  Record that too, so
            # a quote can be traced back to an openable file.
            runlog["environment"]["source_workbook"] = workbook.name
            runlogs.append(runlog)
        if matched_count < len(trace.rows):
            problems.append(
                f"{harness}: {workbook.name} 有 {len(trace.rows) - matched_count} 行未匹配到题目，已跳过"
            )
    return runlogs, problems


def _assert_judges_usable(
    bindings: Sequence[Any], *, allow_degraded: bool
) -> None:
    """Refuse to score when a judge has no reachable model.

    The frozen protocol needs two judges from different model families.  If a
    family resolves to nothing, every dimension comes back ``judge_invalid``
    and the run is unscorable -- so the honest outcome is to stop here rather
    than emit a report that looks like a completed evaluation.  Pass
    ``allow_degraded`` to proceed anyway; the degraded state is then recorded
    in the diagnostics and in the report's limitations.
    """
    dead = [b for b in bindings if b.resolution == "fallback_exhausted"]
    if not dead or allow_degraded:
        return
    detail = "\n".join(
        f"  {b.judge_id} ({b.family}): 尝试 {', '.join(b.candidates)} 全部不可用\n"
        + "\n".join(f"    - {p.model}: {p.detail[:160]}" for p in b.probes)
        for b in dead
    )
    raise RuntimeError(
        "有 Judge 没有可用模型，双模型打分无法成立，已停止评测：\n"
        + detail
        + "\n\n可选处理：\n"
        "  1. 用 HARNESS_EVAL_BASE_URL / HARNESS_EVAL_API_KEY 指向可用的网关；\n"
        "  2. 在 harness_config.toml 的 [[judge.models]] candidates 中改用该网关实际可用的模型 ID；\n"
        "  3. 加 --allow-degraded-judge 强行继续（结果会标记为降级，仅单模型可用）。"
    )


def _assert_judges_disjoint(
    bindings: Sequence[Any], runlogs: Sequence[dict[str, Any]]
) -> list[str]:
    """评委不得与任何被测 harness 同源——用户纪律，硬停。

    见 ``config.assert_judges_disjoint_from_harness`` 的说明。这里负责从
    runlog 里把**实测**的 harness 模型取出来喂给它：取 trace「模型」列归一化后
    的值（``telemetry.model``），也就是各 runner 从平台侧实际取证到的那个。

    **取不到观测值时不静默放过**：那就等于无法证明评委与 harness 不同源。
    这种情况下抛错并提示取证缺口，让调用方显式处理，而不是把「没查到」
    当成「查过没问题」。
    """
    observed: set[str] = set()
    for runlog in runlogs:
        telemetry = runlog.get("telemetry") or {}
        model = str(telemetry.get("model") or "").strip()
        if model:
            observed.add(model)
    clashes = config.assert_judges_disjoint_from_harness(bindings, observed)
    if clashes:
        raise RuntimeError(
            "评委与被测 harness 同源，自评偏见会直接进分数，已停止评测：\n"
            + "\n".join(f"  - {line}" for line in clashes)
            + f"\n\n本批取证到的 harness 模型：{sorted(observed) or '（一个都没取到）'}"
            + "\n\n处理：修改 harness_config.toml 的 [[judge.models]]，"
            "换用不在上述集合里的模型。"
        )
    if not observed:
        raise RuntimeError(
            "没有任何运行取证到 harness 实际模型，「评委不得与被测模型同源」"
            "这条规则无法校验，已停止评测。\n"
            "处理：确认三个 runner 的「模型」列已采集到值（见 config.HARNESS_MODEL_PIN，"
            "以及各 runner 的 _observed_model）。"
        )
    return sorted(observed)


def _mock_judge(packet: dict[str, Any], judge_id: str) -> JudgeOutput:
    """A deterministic stand-in used to exercise the chain without a gateway.

    It scores every dimension 3 and raises no HardGate candidate, so the report
    structure and the composition arithmetic can be checked offline.  Scores
    from a mock run are marked in the diagnostics and must never be published.
    """
    from eval_suite.layer1.judge import JudgeDimension

    dimensions = {
        d["dimension"]: JudgeDimension(
            dimension=d["dimension"], score=3.0,
            reason="mock judge：占位分，不用于发布",
            evidence=[{"quote": "mock", "source": "mock"}],
            confidence=0.0, status="scored",
        )
        for d in packet["rubric"]
    }
    return JudgeOutput(judge_id=judge_id, model=f"mock-{judge_id}", ok=True,
                       dimensions=dimensions, prompt_hash=system_prompt_hash())


def evaluate(
    layout: Layout,
    questions: Sequence[Question],
    bundles: dict[str, TaskBundle],
    contract: dict[str, Any],
    *,
    harnesses: Sequence[str] = config.HARNESSES,
    mock_judge: bool = False,
    judge_client: LLMClient | None = None,
    allow_degraded_judge: bool = False,
    judge_cache: "JudgeCache | None" = None,
    max_workers: int = 1,
    judge_workers: int = 1,
    prefix: str = "",
    gold_source: str = "none",
    usd_cny: float | None = None,
) -> EvalResults:
    """Validators + dual judges + composition, over the frozen traces.

    ``gold_source`` 决定正确性拿哪一份 Gold 当尺子（取值见
    ``config.GOLD_SOURCES``）。默认 ``none``：不使用动态 Gold；``auto`` 表示本批
    独立重拓的 Gold 优先，其次本批显式指定的 Gold 生成者，最后才回到冻结 Gold。

    动态 Gold 是**从本批的 trace 现取**的，所以它总与这一批同期——这正是它存在的
    理由：冻结 Gold 停在 2026-09-15，对 10 月的批不适用，正确性会被整批判成
    ``unknown``（见 ``gold_adapter``）。产物落在 ``03_compiled_assets/dynamic_gold/``，
    **不带 ``--prefix``**：它是本批的输入而不是本次运行的输出，且内容是本批 trace
    的确定性函数，重跑写出来的字节完全相同。
    """
    # ``max_workers`` parallelises candidate runs (Codex/Claude/DSH) and
    # ``judge_workers`` parallelises the two judges inside one run.  The default
    # stays serial when called as a library; the CLI opts in explicitly.
    run_workers = max(1, int(max_workers or 1))
    judge_workers = max(1, int(judge_workers or 1))
    ALOG.configure(layout.logs)
    ALOG.info(
        "evaluate", "评测开始", questions=len(questions),
        harnesses=list(harnesses), gold_source=gold_source,
        mock_judge=bool(mock_judge),
    )
    engine = register()
    question_map = {q.task_id: q for q in questions}
    runlogs, problems = _load_traces(layout, question_map, harnesses)
    if not runlogs:
        raise RuntimeError(
            "没有可评测的运行记录；请先执行 batch，或检查 trace 工作簿是否可读。"
            + (f" 诊断：{problems}" if problems else "")
        )

    for runlog in runlogs:
        bundle = bundles.get(runlog["task_id"])
        runlog["query"] = question_map[runlog["task_id"]].query
        if bundle is not None:
            runlog["validator_observations"] = seed_observations(
                runlog, bundle.directives, bundle.validators
            )
        runlog["environment"]["batch_id"] = layout.batch_id
        runlog["batch_id"] = layout.batch_id
    write_runlogs(runlogs, layout.runlogs / "runlogs.jsonl")

    # 九维里的 L2 三行只有一个分数，来源是过程引擎。必须在评分**之前**算：
    # 否则 `_score_record` 只能退回 Judge 的历史分，17 表与 04 表又会各说各话。
    # 纯确定性计算，不联网；失败也不该阻断评测（降级为"无过程分"，照常跑）。
    try:
        process_qualities, _process_contract = compute_process_qualities(
            layout, runlogs, contract
        )
        process_map = {
            q.run_id: {dim["metric_id"]: dim for dim in q.dimensions}
            for q in process_qualities
        }
        ALOG.info("evaluate", "Layer 2 过程分已就绪", runs=len(process_map))
    except Exception as exc:  # noqa: BLE001 -- 过程分是附加证据，不该拖垮评分
        process_map = {}
        print(f"  ⚠ Layer 2 过程分计算失败，本次按无过程分处理：{exc}")
        ALOG.info("evaluate", "Layer 2 过程分失败", error=str(exc)[:300])

    # ``gold_assertions`` 的替代实现要靠编译产物里的 ``gold_evidence``
    # （冻结资产目录里没有这一项），所以在跑校验前把它交进去。
    set_bundles(bundles)
    # 本批独立重拓的 Gold（若有，见 ``rebuild_gold``）。冻结 Gold 停在 2026-09-15，
    # 对 10 月的批不适用——没有这份覆盖，11 题的正确答案会被判成全错。
    override = gold_adapter.load_override(layout.root)
    gold_adapter.set_override(override)
    if override:
        print(f"  已加载独立重拓 Gold 覆盖：{len(override)} 题 "
              f"（{', '.join(sorted(override))}）")

    # 本批的**动态 Gold**：Gold 生成者（Claude）在跑批阶段与三家同刻作答，这里把
    # 它的回答落成 Gold（见 ``dynamic_gold``）。它与上面那份是**两个来源**，谁优
    # 先由 ``--gold-source`` 决定，默认独立取数优先——一个是独立取数，一个是另一个
    # Agent 的作答，证据强度不同，报告里必须分得开。
    gold_meta: dict[str, Any] = {}
    gold_records: dict[str, dict[str, Any]] = {}
    if gold_source not in config.GOLD_SOURCES:
        raise SystemExit(f"--gold-source 取值非法：{gold_source!r}；"
                         f"可选 {list(config.GOLD_SOURCES)}")
    if gold_source != "none" and not config.GOLD_ENABLED:
        gold_meta = {
            "harness": config.GOLD_HARNESS,
            "reason": "本批使用 --no-gold：动态 Gold 未派发",
            "missing": {q.task_id: "本批未启用动态 Gold" for q in questions},
        }
    elif gold_source != "none":
        # 参照物取被测平台自己的作答日期：Gold 与被测答案**必须同一天**产出来，
        # 否则「同一道题」的两个数分属两个交易日，比出来的差异全是行情差。
        # 参照物取自本批 trace 而不是挂钟——挂钟会在补跑/跨零点时把真话变成假话。
        reference_dates = {
            runlog["task_id"]: str(runlog.get("batch_as_of") or "")
            for runlog in runlogs
        }
        gold_meta = DG.build(layout, questions, harness=config.GOLD_HARNESS,
                             reference_dates=reference_dates)
        gold_records = gold_meta.get("records") or {}
        where = DG.directory(layout.root)
        if gold_records:
            model = gold_meta.get("model") or "未标注"
            print(f"  动态 Gold（来源 {gold_meta['harness']} / {model}）："
                  f"{len(gold_records)} 题 -> {where}")
        else:
            print(f"  ⚠ 未取到动态 Gold：{gold_meta.get('reason') or '轨迹里没有可用的回答'}")
        for task_id, why in sorted((gold_meta.get("missing") or {}).items()):
            print(f"      {task_id}: {why}")
    gold_adapter.set_dynamic_gold(
        gold_records,
        prefer=(gold_source == "dynamic"),
        enabled=(gold_source != "none" and config.GOLD_ENABLED),
    )

    # 逐题手工策展的正确性断言。**优先级高于上面的 Gold 覆盖**：自动从任意
    # 表格形状推「哪些数该核」失败六版（见 correctness_assertions 模块头），
    # 正确性只能逐题手工策展。没有这份断言时适配器才回退到反向核对。
    assertions = gold_adapter.load_assertions(layout.root)
    gold_adapter.set_assertions(assertions)
    if assertions:
        print(f"  已加载策展正确性断言：{len(assertions.get('tasks') or {})} 题")

    reference_summary = reference_answers.summary()
    if reference_summary.get("available"):
        # 四份题集合并评测时 ``summary['workbook']`` 是「、」连接的全名，能长到几百字，
        # 把这一行结论挤得读不出重点。两级显示：一份就写名字，多份写「首份 等 N 份」。
        ref_files = [str(name) for name in (reference_summary.get("workbooks") or [])]
        # 万一摘要里没带 ``workbooks``（老产物），退回单个 ``workbook`` 串，再退就写
        # 一句中性描述——这一行是给人看的，不该因为一个可选字段缺失而把整条评测链断在这里。
        if not ref_files and reference_summary.get("workbook"):
            ref_files = [str(reference_summary["workbook"])]
        ref_label = (
            (Path(ref_files[0]).name if len(ref_files) == 1
             else f"{Path(ref_files[0]).name} 等 {len(ref_files)} 份")
            if ref_files else "题集工作簿"
        )
        print(f"  Judge 参考材料：{reference_summary['tasks']} 题 "
              f"（{ref_label}；"
              f"题卡依据 {reference_summary.get('with_card_fields', 0)}、"
              f"逐字答案 {reference_summary.get('with_answers', 0)}、"
              f"答题骨架 {reference_summary.get('with_skeleton', 0)}、"
              f"参考事实 {reference_summary.get('with_facts', 0)}）")
    static_summary = static_gold.summary()
    if static_summary.get("tasks"):
        # 静态历史 Gold 与动态 Gold 分开报，且这一行先摆明「降级」：两者不是一回事，
        # 混成一行会让人以为历史 Gold 也是本批对照。
        print(f"  Judge 静态历史 Gold（降级参考）：{static_summary['tasks']} 题 "
              f"（{static_summary['materials']} 份材料；"
              f"带时点 {static_summary['with_point_in_time']}、"
              f"带取数口径/边界 {static_summary['with_cautions']}）"
              "—— 按构建时点取数，不得据此判正确性")
    if reference_summary.get("available"):
        # 这里 append 的是 ``problems``（它随后整体成为 ``EvalResults.notes``），
        # **不是** ``results.notes``：``results`` 要到本函数末尾才构造出来，
        # 写 ``results.notes`` 会在有参考材料时直接抛 UnboundLocalError，
        # 把整条评测链断在这里。
        problems.append(
            f"Judge 包已注入题集工作簿的参考材料：{reference_summary['tasks']} 题 "
            f"（{ref_label}）。材料是题卡页的应核事实/核心交付/量表"
            "（或旧版的答题骨架/已核参考事实），不是逐字标准答案；"
            "评委不得按文本相似度加减分。"
        )
    if static_summary.get("tasks"):
        problems.append(
            f"Judge 包另注入前三轮的静态历史 Gold：{static_summary['tasks']} 题。"
            "它是按构建时点取数的历史材料，只作取数口径与历史锚点；"
            "题面涉及时点敏感取数时不得据此判正确性，也不得与动态 Gold 同权。"
        )
    if gold_records:
        print(f"  Judge 动态 Gold 参考：{len(gold_records)} 题")

    asset_root = layout.compile_dir / "asset_root"
    validator_results: dict[str, dict[str, dict[str, Any]]] = {}
    for runlog in runlogs:
        checks = engine.evaluate_run(asset_root, runlog, contract)
        aggregated = {row["dimension"]: row for row in engine.aggregate_results(checks)}
        for dimension, row in aggregated.items():
            # ``aggregate_results`` drops ``observed``/``evidence``, leaving the
            # reports' Validator理由 column empty; rebuild the sentence from the
            # checks it was built from.
            #
            # 引擎按**磁盘短名**分组（``rule["dimension"]`` 原样透出），而
            # ``describe_observation`` 的分支也按短名写死，所以这一段整段留在
            # 线格式里，只把字典的**键**翻成正式口径给下游。
            row["evidence"] = describe_observation(
                dimension, [c for c in checks if c.get("dimension") == dimension]
            )
            # It also builds ``root_cause_ids`` only from roots that carry a
            # number, so a check that concluded *unknown* -- the Gold-gap case --
            # contributes no cause at all and the row reads as unexplained.  Add
            # back the causes it raised but did not score.
            row["root_cause_ids"] = sorted(
                set(row.get("root_cause_ids") or ())
                | {str(c.get("root_cause_id")) for c in checks
                   if c.get("dimension") == dimension and c.get("root_cause_id")}
            )
            row["dimension"] = config.to_metric_id(dimension) or dimension
            row["wire_dimension"] = dimension
            # §9 统一判定记录：把每个校验项自己写下的「适用性／结论／证据／影响／
            # 裁决」原样带进逐维结果。冻结引擎的 aggregate 只留汇总数字，不留过程；
            # 没有这一段，报告就只剩一个分，说不清它是怎么来的。
            decisions = [
                {"check_id": c.get("check_id"), "status": c.get("status"),
                 **(c.get("observed") or {}).get("decision")}
                for c in checks
                if c.get("dimension") == dimension
                and isinstance(c.get("observed"), dict)
                and isinstance((c.get("observed") or {}).get("decision"), dict)
            ]
            if decisions:
                row["decisions"] = decisions
        validator_results[runlog["run_id"]] = {
            str(row["dimension"]): row for row in aggregated.values()
        }

    ALOG.info("evaluate", "解析评委绑定", mock_judge=bool(mock_judge),
              records=len(runlogs))
    # 一个批次只建**一个**客户端：它承载「网关支不支持流式」的结论与模型解析
    # 结果。此前每次 ``judge_once`` 都现建一个 ``LLMClient()``，于是一旦网关不
    # 支持 SSE，180 次调用就要逐个白挨一次 4xx 再回退——慢得没有原因可查。
    client = judge_client or LLMClient()
    bindings = [] if mock_judge else resolve_bindings(
        client, probe=True
    )
    if bindings:
        ALOG.info("evaluate", "评委就绪",
                  bindings={b.judge_id: b.resolved for b in bindings})
    if not mock_judge:
        _assert_judges_usable(bindings, allow_degraded=allow_degraded_judge)
        # 评委不得与被测 harness 同源（用户纪律 1）。放在可用性检查之后：
        # 先确认评委探得到，再确认它探到的那个模型不是被测模型。
        _assert_judges_disjoint(bindings, runlogs)

    # 逐条评分是整条链路里唯一"一次调用可能几分钟"的阶段。先把这个量级说清楚：
    # 否则终端上只有开头一行，人就会以为卡死（历史上真发生过，见 llm.EVENT_SINK
    # 的注释）。这里只是说明，不改变任何判据。
    client_cfg = client.config
    if bindings:
        effective_workers = (
            min(run_workers, max(1, len(runlogs)))
            * min(judge_workers, max(1, len(bindings)))
        )
        judge_timeouts = {
            b.judge_id: client_cfg.timeout_for(b.resolved) for b in bindings
        }
        worst = (
            max(judge_timeouts.values()) * client_cfg.max_retries
            * len(bindings) * len(runlogs) / max(1, effective_workers)
        )
        print(
            "  评委：" + "、".join(f"{b.judge_id}={b.resolved}" for b in bindings)
            + "（单次超时 "
            + "、".join(f"{jid}={seconds:.0f}s" for jid, seconds in judge_timeouts.items())
            + f"；最多 {client_cfg.max_retries} 次）",
            flush=True,
        )
        print(
            f"  Layer 1A 并发：{min(run_workers, len(runlogs))} 条运行并行 × "
            f"每条 {min(judge_workers, len(bindings))} 位评委并行"
            f"（同时在途最多 {effective_workers} 个请求）",
            flush=True,
        )
        print(
            f"  Layer 1A 待评 {len(runlogs)} 条 × {len(bindings)} 位评委；"
            f"纯等待的最坏情况约 {worst / 3600:.1f} 小时（正常每条几十秒）",
            flush=True,
        )
        # 额外请求字段会实质改变模型行为（现在是关掉 qwen 的思考），必须让
        # 读日志的人一眼看到，否则"这条为什么突然变快/变慢"无从解释。
        extra_notes = []
        for binding in bindings:
            extra = config.extra_body_for(binding.resolved)
            if extra:
                extra_notes.append(
                    f"{binding.judge_id}({binding.resolved})="
                    f"{json.dumps(extra, ensure_ascii=False)}"
                )
        if extra_notes:
            print("  额外请求字段：" + "、".join(extra_notes), flush=True)
            ALOG.info("evaluate", "额外请求字段", items=extra_notes)
    records: list[RunRecord] = []
    # 补跑记录（若本批做过整题重发）：挂到每条运行的 failure_profile 上，供 sheet 23
    # 与 HTML 失败视图引用。没有补跑的批次这里是空表，输出与改动前完全一致。
    rerun_map = _rerun_map(layout)
    if rerun_map:
        print(f"  已读取补跑记录 {len(rerun_map)} 格（来自 01_traces/batch_report.json）")

    # §15 的人工裁决是**评分的输入**，不是评分之后的修改。``apply_hardgate`` 只看
    # 候选自带的 ``human_decision``：pending 就按"禁止未裁决即封顶"处理，正式分等于
    # 原始分。所以已裁决的结论必须在构造候选时带进去，否则封顶永远不生效，而产物
    # 上看不出为什么——只有一句"待裁决"。（反过来先评后改的话，``B-HG-002`` 会直接
    # 判违规：封顶不得先于裁决。）
    adjudications = ADJ.load(layout.eval_dir / ADJ.FILE_NAME)
    decisions, decision_problems = ADJ.decision_index(adjudications)
    problems.extend(decision_problems)
    if adjudications:
        print(f"  已读取人工裁决 {len(adjudications)} 条，生效 {len(decisions)} 条")
    # 未裁的条目动辄几十条，逐条打印会把终端变成噪声，人就再也不看这些警告了。
    # 全部原文仍然进 ``problems``（进而进诊断），这里只印前几条并给出总数。
    for note in decision_problems[:3]:
        print(f"  ⚠ {note}")
    if len(decision_problems) > 3:
        print(f"  ⚠ …以及其他 {len(decision_problems) - 3} 条同因说明（原文见诊断）")

    def _evaluate_one(position: int, runlog: dict[str, Any]) -> RunRecord:
        """Score one candidate run; judge calls may fan out internally."""
        task_id = runlog["task_id"]
        print(
            f"  [{position}/{len(runlogs)}] {runlog.get('harness')} "
            f"{runlog.get('run_id')} · {task_id} 评分中",
            flush=True,
        )
        ALOG.info(
            "evaluate", "逐条评分开始", position=position, total=len(runlogs),
            run_id=runlog.get("run_id"), harness=runlog.get("harness"),
            task_id=task_id,
        )
        question = question_map[task_id]
        bundle = bundles[task_id]
        metrics = metrics_from_runlog(runlog)
        budget = bundle.efficiency_budget.get("budget")
        metrics.efficiency_budget = budget
        metrics.efficiency_utilization = utilization(metrics, budget)
        admissible, admission_reason = answer_admission(runlog)

        packet = build_packet(question, bundle, runlog, metrics.to_json())
        judge_outputs: dict[str, JudgeOutput] = {}
        if not admissible:
            # 空答案不送 Judge：既避免为不存在的作答付一次模型费，也避免
            # Judge 对着空文本编出一组「未观察到」的分进入绝对分均值。
            judge_outputs = {
                judge_id: JudgeOutput(
                    judge_id=judge_id, model="", ok=False, error=admission_reason,
                )
                for judge_id in ("J1", "J2")
            }
            # 同一条"没有可评作答"有两种结局，终端必须分开说，否则跑批的人
            # 会看到"不可评"却拿到 0 分（或反之），回头查代码才能明白差在哪：
            # 还有补跑机会 → 不可评（分与权重为 None，不进均值）；
            # 次数已跑满 → 确定性门禁定级（P0 归零保留 / P1 剔除出汇总）。
            print(
                (f"      ✖ 跑满次数仍无可用作答，按 {config.HARDGATE_TIMEOUT_LEVEL} "
                 f"级门禁处置：{admission_reason}"
                 if attempts_exhausted(
                     rerun_map.get((runlog["harness"], task_id)),
                     str(runlog.get("status") or ""),
                 ) else
                 f"      ⊘ 不可评：{admission_reason}"),
                flush=True,
            )
            ALOG.info(
                "evaluate", "跳过Judge调用", run_id=runlog.get("run_id"),
                task_id=task_id, reason=admission_reason,
            )
        elif mock_judge:
            for judge_id in ("J1", "J2"):
                judge_outputs[judge_id] = _mock_judge(packet, judge_id)
        else:
            def _call_judge(binding: Any) -> tuple[Any, JudgeOutput, float]:
                judge_started = time.perf_counter()
                ALOG.info(
                    "judge", "调用开始", judge_id=binding.judge_id,
                    model=binding.resolved, run_id=runlog.get("run_id"),
                    task_id=task_id,
                )
                output = judge_once(
                    client, binding, packet, cache=judge_cache
                )
                return binding, output, round(time.perf_counter() - judge_started, 1)

            if judge_workers > 1 and len(bindings) > 1:
                with ThreadPoolExecutor(
                    max_workers=min(judge_workers, len(bindings)),
                    thread_name_prefix="judge",
                ) as judge_pool:
                    futures = [judge_pool.submit(_call_judge, b) for b in bindings]
                    outcomes = [future.result() for future in as_completed(futures)]
            else:
                outcomes = [_call_judge(binding) for binding in bindings]

            for binding, output, elapsed in outcomes:
                judge_outputs[binding.judge_id] = output
                ALOG.info(
                    "judge", "调用返回", judge_id=binding.judge_id,
                    model=output.model, ok=bool(output.ok),
                    tokens=(output.usage or {}).get("total_tokens"),
                    elapsed_seconds=elapsed,
                    error=(output.error or "")[:200],
                )
                tokens = (output.usage or {}).get("total_tokens")
                print(
                    f"      {binding.judge_id} {output.model} "
                    + ("ok" if output.ok else "失败")
                    + f" · {elapsed:.1f}s · {tokens if tokens else '—'} tokens"
                    + ("" if output.ok else f" · {(output.error or '')[:120]}"),
                    flush=True,
                )

        ALOG.info(
            "evaluate", "逐条评分完成", position=position, total=len(runlogs),
            run_id=runlog.get("run_id"), harness=runlog.get("harness"),
            task_id=task_id,
            judges={jid: {"ok": bool(o.ok), "model": o.model,
                          "tokens": (o.usage or {}).get("total_tokens"),
                          "error": (o.error or "")[:160]}
                    for jid, o in judge_outputs.items()},
        )
        # 共识按正式口径的维度名对齐：packet 的 ``rubric`` 已在 ``build_packet``
        # 里翻过口径，这里直接沿用同一份，避免出现第二处翻译。
        dimensions = [d["dimension"] for d in packet["rubric"]]
        consensus = compute_consensus(
            judge_outputs.get("J1") or _mock_judge(packet, "J1"),
            judge_outputs.get("J2") or _mock_judge(packet, "J2"),
            dimensions,
        )
        hardgates = [
            HardGateFinding(
                rule_id=f"HG-{c['label']}",
                label=c["label"],
                level=c.get("level") or "P1",
                agreement=c.get("agreement") or "",
                # 待裁决的候选仍以 ``pending`` 进池：它同时是 §15 异常池的入口和
                # ``B-HG-003`` 的计数依据，贴上结论就再也数不出"还有几条没裁"。
                human_decision=decisions.get(
                    (runlog["run_id"], str(c["label"])), "pending"
                ),
                proposed_by=list(c.get("judges") or []),
                judge_reasons=dict(c.get("reasons") or {}),
                judge_evidence=dict(c.get("evidence") or {}),
                reason="；".join(
                    f"{jid}: {text}" for jid, text in (c.get("reasons") or {}).items()
                )[:1500],
                evidence="；".join(
                    f"{jid}: {text}" for jid, text in (c.get("evidence") or {}).items()
                )[:1500],
            )
            for c in merge_hardgate_candidates(
                judge_outputs.get("J1") or _mock_judge(packet, "J1"),
                judge_outputs.get("J2") or _mock_judge(packet, "J2"),
            )
        ]

        # 重跑记录挂在 failure_profile 里，而不是新开一个字段：sheet 23「失败与重试
        # 明细」与 HTML 的失败视图都按这个字典取数，挂在这里两边自动带上，不必再改
        # 两处取数口径。补跑**不**参与 Layer 1 的首次失败扣分——扣分算的是「调用失败
        # 了几次」，重跑算的是「这一格重发过」，两件事分开记、分开用。
        rerun_info = rerun_map.get((runlog["harness"], task_id))
        failure_profile = FP.profile_failures(runlog)
        if rerun_info:
            failure_profile["rerun"] = dict(rerun_info)
        record = RunRecord(
            failure_profile=failure_profile,
            run_id=runlog["run_id"], harness=runlog["harness"], task_id=task_id,
            runlog=runlog, metrics=metrics,
            validator_dims=validator_results.get(runlog["run_id"], {}),
            process_dims=process_map.get(runlog["run_id"], {}),
            judge_outputs=judge_outputs, consensus=consensus,
            hardgates=hardgates, question=question, bundle=bundle,
        )
        _score_record(record, bundle, contract)
        p1 = (record.scores or {}).get("P1")
        if p1 is not None:
            print(
                f"      → {record.harness} {task_id} 完成："
                f"P1 {getattr(p1, 'official_score', None)}"
                f"（{getattr(p1, 'result_status', '')}）",
                flush=True,
            )
        return record

    if run_workers > 1 and len(runlogs) > 1:
        records_by_position: dict[int, RunRecord] = {}
        with ThreadPoolExecutor(
            max_workers=min(run_workers, len(runlogs)),
            thread_name_prefix="eval",
        ) as run_pool:
            futures = {
                run_pool.submit(_evaluate_one, position, runlog): position
                for position, runlog in enumerate(runlogs, start=1)
            }
            for future in as_completed(futures):
                records_by_position[futures[future]] = future.result()
        records = [records_by_position[i] for i in range(1, len(runlogs) + 1)]
    else:
        records = [
            _evaluate_one(position, runlog)
            for position, runlog in enumerate(runlogs, start=1)
        ]

    results = EvalResults(
        batch_id=layout.batch_id,
        batch_as_of=next((r["batch_as_of"] for r in runlogs if r.get("batch_as_of")), ""),
        generated_at=datetime.now().isoformat(timespec="seconds"),
        questions=question_map, bundles=bundles, records=records,
        judge_bindings=[b.to_json() for b in bindings],
        prompt_version=system_prompt_hash(),
        notes=list(problems),
    )
    results.perspectives = perspective_scores(
        [r.scores["P1"] for r in records if "P1" in r.scores]
    )
    results.metrics_by_harness = {
        harness: aggregate([r.metrics for r in records if r.harness == harness])
        for harness in sorted({r.harness for r in records})
    }
    results.evidence = build_evidence(records)
    results.diagnostics = _diagnostics(layout, results, contract, mock_judge)
    # 派生资产必须能在这份报告里被一眼认出来：这些题的 Validator 规则是按题卡
    # 现推的（未冻结），HardGate 与冻结 Gold 为空。分数照常算，但**不能**当作
    # 正式评分或正式排名发布——把这句话写进 notes，读者才知道该信到什么程度。
    derived_tasks = sorted(
        tid for tid, bundle in bundles.items()
        if str((bundle.task or {}).get("status") or "").startswith("derived_from_workbook")
    )
    if derived_tasks:
        shown = "、".join(derived_tasks[:8])
        if len(derived_tasks) > 8:
            shown += f" 等 {len(derived_tasks)} 题"
        results.diagnostics["派生资产"] = {
            "count": len(derived_tasks),
            "tasks": derived_tasks,
            "formal_scoring_allowed": False,
            "note": "无冻结资产包：Validator 规则由题卡现推且未冻结，HardGate 与冻结 Gold 为空。",
        }
        results.notes.append(
            f"⚠️ 有 {len(derived_tasks)}/{len(bundles)} 道题**没有冻结资产包**（{shown}）："
            "这些题的 Validator 规则由题卡现推（效率可出分；正确性/覆盖度/功能路径"
            "只落审计记录，不形成分数上限），HardGate 候选与冻结 Gold 为空，"
            "因此本批结果**不能作为正式评分或正式排名发布**。"
        )
    # 正确性拿什么当尺子，必须能在产物里查出来：冻结 Gold 停在 9-15，独立重拓的
    # Gold 与 Claude 动态 Gold 都是本批同期取来的，三者强度不同，报告若只说
    # 「正确性 = 3.4 分」而不说尺子是哪一把，读者无从判断该信到什么程度。
    results.diagnostics["Gold对照"] = {
        "口径": gold_source,
        "生效": gold_adapter.dynamic_gold_source(),
        "来源目录": str(DG.directory(layout.root)),
        "独立重拓Gold题数": len(override),
        "独立重拓Gold": sorted(override),
        "动态Gold题数": len(gold_records),
        "动态Gold": sorted(gold_records),
        "动态Gold来源harness": config.GOLD_HARNESS if gold_records else "",
        "动态Gold来源模型": gold_meta.get("model") or "",
        "动态Gold基准日": gold_meta.get("base_date") or "",
        "未生成的动态Gold": dict(sorted((gold_meta.get("missing") or {}).items())),
    }
    # Judge 包现在会带参考材料；这件事必须能在产物里查到，否则读者看到
    # 「正确性 3 分」时无法判断评委到底有没有参考答案、参考的是哪一份。
    results.diagnostics["Judge参考材料"] = {
        **reference_summary,
        "动态Gold题数": len(gold_records),
        "动态Gold": sorted(gold_records),
    }
    if gold_records:
        results.notes.append(
            f"本批正确性对照用「{config.GOLD_HARNESS} 动态 Gold」（来源模型 "
            f"{gold_meta.get('model') or '未标注'}，{len(gold_records)}/{len(questions)} 题）："
            "它是 Gold 生成者对同一道题的独立作答，不是独立取数、也不是标准答案。"
            "核对沿用反向核对——只问被测答案的数值主张能否在这份文本里找到，"
            "命中不构成「正确」的证明，未命中才构成可疑。它天生的偏松方向一并说明："
            "Gold 通常比被测答案长，可核面更大，命中率会偏高；所以这一维只宜作"
            "平台之间的相对参照，不宜与冻结 Gold 下的正确性分直接比较。"
        )
    no_gold = sorted(gold_meta.get("missing") or {})
    if no_gold:
        results.notes.append(
            f"有 {len(no_gold)} 道题没有动态 Gold（{'、'.join(no_gold)}），"
            "这几题的正确性退回 unknown、不进分母（**未按 0 分填充**）：Gold 生成者"
            "在那几格没跑成或输出过短，拿一段被截断的回答当标准答案比没有 Gold 更坏。"
        )
    # Gold 生成者实测用的是哪个模型，要么与被测平台同源、要么不同源——这件事必须
    # 吵出来（评委不得与被测同模型是同一条道理）：同源时「与 Gold 一致」里混进了
    # 「与同款模型的一致」，正确性会系统性偏松，而分数上看不出来。
    gold_model = str(gold_meta.get("model") or "").strip()
    if gold_records and gold_model:
        observed = (results.diagnostics.get("控制条件") or {}).get(
            "各平台观测到的后端模型") or {}
        same = sorted(
            harness for harness, labels in observed.items()
            if any(_same_model_family(label, gold_model) for label in labels)
        )
        if same:
            results.notes.append(
                f"⚠ 动态 Gold 的来源模型（{gold_model}）与 {'、'.join(same)} 观测到的"
                "后端模型**同源**：同源会让「与 Gold 一致」部分退化成「与同款模型的一致」，"
                "正确性这一维因此系统性偏松。要收紧就用 --gold-source none 跑一批对照，"
                "或把 Gold 生成者换到另一个家族的模型上（config.GOLD_MODEL_PIN）。"
            )
    if gold_source == "none":
        results.notes.append(
            "本次运行未使用动态 Gold，正确性只落在独立重拓 Gold / 冻结 Gold 上。"
            "这是默认口径，不是失败；本次也不会重算或删除已落盘的动态 Gold 文件"
            "（那是本批的输入，不是本次的产物）。"
        )
    if judge_cache is not None and judge_cache.path:
        results.diagnostics["Judge缓存"] = judge_cache.summary()
        results.notes.append(
            f"Judge 输出按（模型、系统提示词、逐题 packet）三元组的哈希缓存于 {judge_cache.path}；"
            "未命中时调用网关并写入，命中时直接复用，故重跑 eval 不会因模型采样漂移而改变分数"
            "（同一批 trace 重跑会使分数发生漂移）。"
            "需要重新采样时删除该目录或加 --refresh-judge。"
        )
    if mock_judge:
        results.notes.append(
            "本次运行使用了 --mock-judge：所有 Judge 维度分为占位值 3，结果仅供结构核对，禁止对外发布。"
        )
    # 三平台钉模型这件事本身不再写进报告正文（2026-10-27 用户口径：三家钉的是
    # 同一个模型，写成一栏控制条件反而把「写法差异」误读成「条件不一致」）。
    # 钉模型的事实仍在诊断与审计产物里可查：diagnostics["控制条件"]、09_版本与审计。
    # ---- 评测侧 token 与成本（Judge + 动态 Gold） ---------------------
    # 跑批 trace 的成本列只覆盖三个被测平台；评委与 Gold 是**评测过程本身**
    # 烧掉的 token，必须单独记，否则「这批评测花了多少钱」只能靠估算。
    gold_rows: list[Any] = []
    try:
        gold_workbook = (find_trace_workbooks(layout.traces).get(config.GOLD_HARNESS)
                         if config.GOLD_ENABLED else None)
        if gold_workbook is not None:
            gold_trace = read_trace_workbook(gold_workbook, config.GOLD_HARNESS)
            matched_gold = match_questions(gold_trace.rows, list(questions))
            by_index = {row.index: row for row in gold_trace.rows}
            gold_rows = [by_index[i] for i in sorted(matched_gold) if i in by_index]
    except Exception as exc:  # 统计失败不阻断评测，如实记一句
        results.notes.append(f"Gold token 统计读取 trace 失败：{exc}")
    from eval_suite.core import usage_cost as _usage_cost

    # 成本账从「评委开始」改成「整批开始」：跑批侧（三平台 + 子 Agent）与
    # 评测侧（Judge + 动态 Gold）放进同一个 payload，报告才能给出完整模型账单。
    results.diagnostics["评测成本"] = _usage_cost.collect_usage(
        results.records,
        gold_rows=gold_rows,
        gold_model=gold_model or config.GOLD_MODEL_PIN,
        gold_harness=config.GOLD_HARNESS,
        usd_cny=usd_cny,
    )
    _cost = results.diagnostics["评测成本"]
    ALOG.info(
        "evaluate", "评测完成", records=len(results.records),
        judge_calls=sum(int(j.get("calls") or 0) for j in _cost.get("judges") or []),
        judge_tokens=sum(float((j.get("tokens") or {}).get("total_tokens") or 0)
                         for j in _cost.get("judges") or []),
        gold_runs=(_cost.get("gold") or {}).get("runs"),
        gold_tokens=((_cost.get("gold") or {}).get("tokens") or {}).get("total_tokens"),
        judge_cost=(_cost.get("totals") or {}).get("judges"),
        gold_cost=(_cost.get("totals") or {}).get("gold"),
        harness_cost=(_cost.get("totals") or {}).get("harness"),
        grand_cost=(_cost.get("totals") or {}).get("grand"),
    )
    _dump(results, layout, prefix=prefix)
    return results


#: 确定性门禁（跑满次数仍无可用作答）的 ``rule_id``。与 Judge 候选的
#: ``HG-<规则名>`` 分开，报告「对应HardGate裁决ID」列引用时一眼看得出这条
#: 不是某位裁判提的。
EXHAUSTED_GATE_RULE_ID = "HG-EXHAUSTED"


def _is_timeout_status(status: str) -> bool:
    """状态串是不是「窗口用完了」（超时 / 被终止 / 空转），而不是「跑挂了」。"""
    return any(token in str(status or "").strip().lower()
               for token in _TIMEOUT_STATUS_TOKENS)


def attempts_exhausted(info: Any, status: str) -> bool:
    """这一格是不是「跑满 ``MAX_CELL_ATTEMPTS`` 次仍拿不出可评作答」？

    只看三件**可复核的事实**，全部来自 ``batch_report.json`` 的 ``rerun.cells``
    （补跑当场写下的记录），不是从分数反推的：

      1. 派发次数 ``dispatches`` 达到 ``config.MAX_CELL_ATTEMPTS``
         （1 次首发 + 最多 ``MAX_REPAIR_ROUNDS`` 次补跑，跨调用累计）；
      2. 最后一次补跑**没有转好**（``action`` 为 ``still_bad`` / ``no_output``）；
      3. 最终状态属于**超时/被终止**这一类，而不是"跑起来了但答得差"。

    第 3 条是这条规则与"答得不好"的分界：超时是**窗口/平台**的问题，能推出
    "这个平台对这道题就是答不出来"；答得差是**答案**的问题，那该由 Judge 按维度
    扣分。

    与 :func:`exhausted_attempts_gate` 分开，是因为**终端横幅**要在记录建起来
    之前就问同一件事（见 ``evaluate`` 里跳过 Judge 调用那一段）：判据若各写一遍，
    迟早出现"横幅说不可评、报告写 0 分"这种两处对不上账的情况。
    """
    if not isinstance(info, Mapping):
        return False
    if status_is_external_fault(str(status or "")):
        # 外部原因（余额不足 / 跑批配置不可用）不能算「跑满次数仍答不出来」：
        # 那几次派发压根没走到模型。封顶它等于把账户没充钱、模型名钉错的账
        # 记在平台头上。
        return False
    try:
        dispatches = int(info.get("dispatches") or 0)
    except (TypeError, ValueError):
        dispatches = 0
    if dispatches < config.MAX_CELL_ATTEMPTS:
        return False
    if str(info.get("action") or "") not in ("still_bad", "no_output"):
        return False
    return _is_timeout_status(str(status or ""))


def exhausted_attempts_gate(record: "RunRecord") -> "HardGateFinding | None":
    """把 :func:`attempts_exhausted` 判定的那一格包成一条确定性 HardGate。

    Judge 候选与本函数的区别见 ``scoring.HardGateFinding.deterministic``：
    前者是"某位裁判认为这里有问题"，必须等人裁决；后者是可复核事实，当场生效。
    """
    info = (record.failure_profile or {}).get("rerun")
    status = str(record.runlog.get("status") or "").strip()
    if not attempts_exhausted(info, status):
        return None
    dispatches = int((info or {}).get("dispatches") or 0)

    level = config.HARDGATE_TIMEOUT_LEVEL
    last = (str(info.get("final_state") or "").strip()
            or str(info.get("first_reason") or "").strip() or "未标注原因")
    effect = ("保留该题，按封顶值归零" if level == "P0"
              else "把该题从该平台的汇总中剔除（明细保留、运行分母单列）")
    return HardGateFinding(
        rule_id=EXHAUSTED_GATE_RULE_ID,
        label=config.HARDGATE_TIMEOUT_LABEL,
        level=level,
        agreement="确定性规则（非 Judge 候选）",
        reason=(f"{config.HARDGATE_TIMEOUT_LABEL}：该题在该平台共派发 {dispatches} 次"
                f"（上限 {config.MAX_CELL_ATTEMPTS} 次），每次都没在窗口内交出可评"
                f"作答；最后一次重发后复检仍不合格（{last}）。"
                f"按 {level} 级处置：{effect}。"),
        evidence=(f"派发 {dispatches} 次 = 1 次首发 + {dispatches - 1} 次补跑"
                  f"（batch_report.json 的 rerun.cells.dispatches）；"
                  f"最终状态「{status or '未标注'}」"),
        # 确定性规则当场生效：没有"谁提出"这一说，也不需要人工裁决才封顶。
        human_decision="confirmed",
        deterministic=True,
        proposed_by=[],
        judge_reasons={},
        judge_evidence={},
        # 刻意**不**填 ``human_decision_label``：报告把它直接写进「人工决定」列，
        # 而那一列有下拉枚举约束（HUMAN_DECISIONS）。填一句自由文本等于往受控
        # 枚举里塞一个非法值，"系统自动生效"这件事写在「提出方」「裁决状态」和
        # 「处理效果」三列里，比塞进枚举更清楚。
        human_effect=f"系统确定性规则自动生效：该题按 {level} 级处置",
    )


def _view_exclusions(policy: Mapping[str, Any]) -> tuple[str, ...]:
    """视角政策排除 + 本批运行时追加排除（``--exclude-dimensions``）。

    资产里写的是短名（``efficiency``），维度名是 metric_id，所以统一翻一次；
    运行时追加的那部分在入口处已经翻好，直接拼上去即可。
    """
    raw = [*(policy.get("normalization", {}).get("exclude_dimensions") or ()),
           *config.EXTRA_EXCLUDED_DIMENSIONS]
    return tuple(config.to_metric_id(str(d)) or str(d) for d in raw)


def mark_exhausted_attempts(record: RunRecord, bundle: TaskBundle,
                            finding: HardGateFinding) -> None:
    """跑满次数仍拿不出可评作答：**按 0 分收口**，而不是「不可评」。

    与 :func:`mark_not_scorable` 的分工是本模块最容易搞混的一处，两者回答的是
    两个不同的问题：

    * ``mark_not_scorable``：**这里没有东西可判**。分与权重一律 ``None``——
      正确，因为"没观测到"不能被写成一个数值（§8.6）。
    * 本函数：**给了 ``MAX_CELL_ATTEMPTS`` 个完整窗口，一个都没交出来**。
      这是一条关于平台能力的结论，必须落到分上。写成 ``None`` 会让它从平台
      均值里被静默剔除，而"被剔除"和"跑得很好"在汇总表上长得一模一样。

    所以这里刻意与 ``mark_not_scorable`` 相反：维度分是真 0（不是缺分），原始分为
    0，正式分由确定性门禁封顶。逐维网格照样建出来——读者要能逐维看到"9 维全是
    0"，而不是一张空表。裁判那一侧的分仍然清空：对着"没有作答"打出来的分不是
    分数，报告里以"未评分（原因）"呈现。
    """
    record.hardgates = [finding]
    level = finding.level
    note = (f"跑满 {config.MAX_CELL_ATTEMPTS} 次仍无可用作答"
            f"（{level} 级门禁）：按 0 分计")
    frozen = load_frozen()
    for key, policy in (("P1", frozen.perspective_p1), ("P2", frozen.perspective_p2)):
        excluded = _view_exclusions(policy)
        dimensions = build_dimension_scores(
            weights=bundle.weights,
            ownership=bundle.ownership,
            consensus=record.consensus,
            validator_dimensions=record.validator_dims,
            exclude_dimensions=excluded,
            process_dimensions=record.process_dims,
        )
        for dimension in dimensions:
            if dimension.score_status == "excluded_by_policy":
                continue
            # 裁判分清空：空答案上的打分不是分数。Validator 观测保留作审计。
            dimension.judge_primary = None
            dimension.judge_secondary = None
            dimension.judge_difference = None
            dimension.judge_consensus = None
            dimension.consensus_rule = ""
            dimension.final_score = 0.0
            dimension.final_source = "timeout_zero"
            dimension.score_status = "scored"
            dimension.note = note
            dimension.mandatory_review = False
            dimension.review_reason = ""
            dimension.manual_adjustment = {}
        total_weight = sum(
            d.weight for d in dimensions if d.score_status != "excluded_by_policy"
        )
        official = official_score_for(0.0, [finding])
        record.scores[key] = RunScore(
            run_id=record.run_id,
            harness=record.harness,
            task_id=record.task_id,
            scorecard_id=bundle.scorecard_id,
            mode=record.question.expected_mode if record.question else "",
            dimensions=dimensions,
            raw_score=0.0,
            available_weight=total_weight,
            total_weight=total_weight,
            scored_dimension_count=sum(
                1 for d in dimensions
                if d.score_status not in {"excluded_by_policy", "not_applicable"}
            ),
            process_penalty=0.0,
            penalty_reason=note,
            deducted_score=0.0,
            failure_profile=dict(record.failure_profile or {}),
            hardgate=[finding],
            hardgate_level=level,
            capped_score=official,
            official_score=official,
            result_status="pending_adjudication",
            not_scorable_reason="",
            needs_human_review=False,
            review_reasons=[finding.reason],
            judge_ok=all(o.ok for o in record.judge_outputs.values()),
            judge_error="; ".join(
                o.error for o in record.judge_outputs.values() if o.error
            )[:500],
            aggregation_excluded=(level == "P1"),
            aggregation_excluded_reason=(
                f"{config.HARDGATE_TIMEOUT_LABEL}（{level}）：跑满 "
                f"{config.MAX_CELL_ATTEMPTS} 次仍无可用作答"
            ) if level == "P1" else "",
        )


def mark_not_scorable(record: RunRecord, bundle: TaskBundle, reason: str) -> None:
    """把一条运行固定为「不可评」，并保留逐维审计网格。

    这不是零分：零分表示答错了，不可评表示没有答案可判。因此原始分、正式分、
    可用权重全部为 ``None/0``，平台汇总只把它计入运行数，不计入可评分运行数。
    """
    # 运行级的旧 HardGate 候选也一并清空：它们是 Judge 对空答案提出的候选，
    # 不应继续出现在 §15 异常池或 Layer 3 门禁计数里。
    record.hardgates = []
    frozen = load_frozen()
    for key, policy in (("P1", frozen.perspective_p1), ("P2", frozen.perspective_p2)):
        excluded = _view_exclusions(policy)
        dimensions = build_dimension_scores(
            weights=bundle.weights,
            ownership=bundle.ownership,
            consensus=record.consensus,
            validator_dimensions=record.validator_dims,
            exclude_dimensions=excluded,
            process_dimensions=record.process_dims,
        )
        for dimension in dimensions:
            if dimension.score_status == "excluded_by_policy":
                continue
            # 空答案上产生的 Judge 分与 Validator 分都不能成为这一维的分数。
            # 输入观测保留作审计；最终分、来源与状态统一改成不可评。
            dimension.judge_primary = None
            dimension.judge_secondary = None
            dimension.judge_difference = None
            dimension.judge_consensus = None
            dimension.consensus_rule = ""
            dimension.final_score = None
            dimension.final_source = "not_scored"
            dimension.score_status = "unscorable_missing_evidence"
            dimension.note = f"不可评：{reason}"
            dimension.mandatory_review = False
            dimension.review_reason = ""
            dimension.manual_adjustment = {}
        total_weight = sum(
            d.weight for d in dimensions if d.score_status != "excluded_by_policy"
        )
        record.scores[key] = RunScore(
            run_id=record.run_id,
            harness=record.harness,
            task_id=record.task_id,
            scorecard_id=bundle.scorecard_id,
            mode=record.question.expected_mode if record.question else "",
            dimensions=dimensions,
            raw_score=None,
            available_weight=0.0,
            total_weight=total_weight,
            scored_dimension_count=0,
            process_penalty=0.0,
            penalty_reason="",
            deducted_score=None,
            failure_profile=dict(record.failure_profile or {}),
            hardgate=[],
            hardgate_level="无",
            capped_score=None,
            official_score=None,
            result_status="not_scorable",
            not_scorable_reason=reason,
            needs_human_review=False,
            review_reasons=[reason],
            judge_ok=False,
            judge_error=reason[:500],
        )


def _score_record(record: RunRecord, bundle: TaskBundle, contract: dict[str, Any]) -> None:
    """Compose both perspectives for one run."""
    admissible, admission_reason = answer_admission(record.runlog)
    # 采集卡门禁与「跑满次数」两条口径在这里合流，顺序不能反：
    #
    #   门禁说"这一格没有可评的对象"；次数说"这件事已经给过 N 次机会了"。
    #   只有两者同时成立，才谈得上"这个平台对这道题就是回答不了"——也才轮得到
    #   确定性门禁定级（P0 归零保留 / P1 从汇总里剔除）。只看门禁会把它当普通的
    #   "不可评"静默拿掉；只看次数则会把"窗口内答出来了但答得短"也一并归零。
    #
    # 正常流程下这两条都不会同时成立：门禁卡住的格子会被 ``repair_gaps`` 重发，
    # 收回来重新走同一条门禁，通过了就照常评分（见 ``repair_gaps`` 的说明）。
    # 走到这里还同时成立的，就是三次都没交出来的那一格。
    gate = exhausted_attempts_gate(record)
    if not admissible and gate is not None:
        mark_exhausted_attempts(record, bundle, gate)
        return
    if not admissible:
        mark_not_scorable(record, bundle, admission_reason)
        return
    frozen = load_frozen()
    for key, policy in (("P1", frozen.perspective_p1), ("P2", frozen.perspective_p2)):
        # 资产里写的是短名（``efficiency``），维度名是 metric_id。这里统一翻一次，
        # 否则 P2 的「排除效率」永远匹配不上，两个视角会算出同一个分。
        excluded = _view_exclusions(policy)
        dimensions = build_dimension_scores(
            weights=bundle.weights,
            ownership=bundle.ownership,
            consensus=record.consensus,
            validator_dimensions=record.validator_dims,
            exclude_dimensions=excluded,
            process_dimensions=record.process_dims,
        )
        score, available, total, count = weighted_score(
            dimensions, exclude_dimensions=excluded
        )
        # 首次失败扣分（确定性、视角无关）：两个视角扣同一个数，因为"跑的时候
        # 失败过几次"与"从哪个视角看"无关。先扣分再封顶——封顶是这一段的上限，
        # 扣分是这次执行的信用损耗，顺序反了会让扣分被封顶吞掉。
        deducted, penalty, penalty_reason = FP.apply_process_penalty(
            score, record.failure_profile or {}
        )
        level, capped, status = apply_hardgate(deducted, record.hardgates)
        record.scores[key] = RunScore(
            run_id=record.run_id, harness=record.harness, task_id=record.task_id,
            scorecard_id=bundle.scorecard_id, mode=record.question.expected_mode,
            dimensions=dimensions, raw_score=score, available_weight=available,
            total_weight=total, scored_dimension_count=count,
            process_penalty=penalty, penalty_reason=penalty_reason,
            deducted_score=deducted, failure_profile=dict(record.failure_profile or {}),
            hardgate=list(record.hardgates), hardgate_level=level,
            capped_score=capped,
            # 正式分 = 原始加权分 − 过程扣分；HardGate 封顶仍要人工裁决后才生效，
            # 所以裁决未完成前不把 capped 当官方分（同原口径）。
            official_score=deducted,
            result_status=status if record.hardgates else "scored",
            needs_human_review=any(h.human_decision == "pending" for h in record.hardgates),
            judge_ok=all(o.ok for o in record.judge_outputs.values()),
            judge_error="; ".join(
                o.error for o in record.judge_outputs.values() if o.error
            )[:500],
        )
    del contract


def _test_set_label(layout: Layout) -> str:
    """本批题集标签，用于区分同目录里换题集留下的旧报告。

    **必须与报告文件名用同一个函数**（:func:`report_prefix`）。``batch_report`` 里
    只有内部派发用的 ``query_testset.xlsx``，拿它的 stem 当标签永远匹配不上
    ``Smoke12_…`` / ``ARCH…`` 这类真实报告名——那会让「正式评测报告」一行又去列
    旧文件。
    """
    del layout  # 标签只由题集配置决定；保留参数是为了与其它 _xxx(layout) 同形
    return report_prefix()

def _run_denominators(layout: Layout, results: EvalResults) -> dict[str, Any]:
    """把「计划／有效／受限／失败」四个分母落进诊断，供报告与 Layer 3B 共用。

    方案 §16 要求四项分母一致，§8.4 要求被排除的运行单列。这两件事必须由**同一
    份计算**产出一份清单：报告里写一个数、可信性检查另算一个数，最终只会得到
    「报告说 90、检查说 88」这种没法裁决的分歧。
    """
    runlogs: list[dict[str, Any]] = []
    path = layout.runlogs / "runlogs.jsonl"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                try:
                    runlogs.append(json.loads(line))
                except json.JSONDecodeError:
                    continue

    planned, missing_cells = 0, []
    report_path = layout.eval_dir / "layer3a_report.json"
    if report_path.exists():
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            report = {}
        for check in report.get("checks") or []:
            if str(check.get("check_id")) != "A1-001":
                continue
            observed = check.get("observed_value")
            if isinstance(observed, str):
                try:
                    observed = json.loads(observed)
                except json.JSONDecodeError:
                    observed = {}
            observed = observed if isinstance(observed, Mapping) else {}
            try:
                planned = int(observed.get("expected_runs") or 0)
            except (TypeError, ValueError):
                planned = 0
            missing_cells = list(observed.get("missing_cells") or [])

    # A1-001 的 expected_runs 有时是 0：那通常不是"本批没有计划"，而是准入跑在
    # runlog 落盘之前（旧批次就是这么来的）。此时用 batch_report 的派发清单重建
    # 计划数——否则分母检查会拿 0 去比 3，把一个陈旧报告读成"运行多出来了"。
    if not planned:
        report_path = layout.traces / "batch_report.json"
        if report_path.exists():
            try:
                batch_report = json.loads(report_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                batch_report = {}
            runners = batch_report.get("runners") or {}
            evaluated = [name for name, entry in runners.items()
                         if str(entry.get("role") or "") != "gold"]
            per_harness = max(
                (len((runners[name].get("questions") or {})) for name in evaluated),
                default=0,
            )
            repeats = [1]
            cells: dict[tuple[str, str], int] = {}
            for row in runlogs:
                key = (str(row.get("harness")), str(row.get("task_id")))
                cells[key] = cells.get(key, 0) + 1
            if cells:
                repeats = [max(cells.values())]
            planned = per_harness * len(evaluated) * (repeats[0] if repeats else 1)

    records = [
        {
            "run_id": record.run_id,
            "hardgates": [dict(findings.__dict__) for findings in record.hardgates],
            "scores": {key: score.to_json() for key, score in record.scores.items()},
        }
        for record in results.records
    ]
    return _denominator_profile(
        runlogs, records, planned=planned, missing_cells=missing_cells,
    )


def _diagnostics(
    layout: Layout, results: EvalResults, contract: dict[str, Any], mock: bool
) -> dict[str, Any]:
    frozen = load_frozen()
    gold_tasks = sorted(
        task_id for task_id, bundle in results.bundles.items()
        if bundle.ownership.get("L1_CORRECTNESS") == "validator_only"
    )
    diagnostics: dict[str, Any] = {
        "versions": {
            "协议版本": config.PROTOCOL_VERSION,
            "效率公式": config.EFFICIENCY_FORMULA_ID,
            "Judge提示词版本": system_prompt_hash(),
            "验证器引擎": contract.get("engine_version", ""),
            "父合同": contract.get("parent_contract", ""),
            "派生的验证合同": contract.get("contract_id", ""),
        },
        "batch_id": layout.batch_id,
        "输出目录": str(layout.root),
        "测评集": _test_set_label(layout),
        "mock_judge": mock,
        "normalization": {
            "P1": "按实际可评分权重归一；不可评分维度不补零",
            "P2": "排除 efficiency 维度后按可用权重归一",
        },
        "perspective_ids": {
            "P1": frozen.perspective_p1.get("policy_id", "P1"),
            "P2": frozen.perspective_p2.get("policy_id", "P2"),
        },
        "policy_ids": {
            "P1": frozen.perspective_p1.get("policy_id", ""),
            "P2": frozen.perspective_p2.get("policy_id", ""),
        },
        # 这里的 gold_tasks 是「correctness 归属 validator_only」，即绑定了 Gold
        # 契约、走 gold_assertions 通道的题目——不等于 Gold 完整度（freeze_assessment）
        # 为 complete 的题目。二者不可混为一谈：本轮 3 道实跑题全部绑定了 Gold 契约，
        # 但它们的 freeze_assessment 均为 partial，故 correctness 仍全部 unknown。
        "走Gold对照的题目数": len(gold_tasks),
        "走Gold对照的题目": gold_tasks,
        "correctness非validator_only的题目数": len(results.bundles) - len(gold_tasks),
        "跑批脚本": {h: str(p) for h, p in config.BATCH_RUNNERS.items()},
        "Judge可用性": [
            {
                "judge_id": b.get("judge_id", ""),
                "family": b.get("family", ""),
                "resolved": b.get("resolved", ""),
                "resolution": b.get("resolution", ""),
                "candidates": b.get("candidates", []),
            }
            for b in results.judge_bindings
        ],
        "Judge自清候选数": sum(
            output.cleared_candidates
            for record in results.records
            for output in record.judge_outputs.values()
        ),
        "控制条件": _control_conditions(results, frozen),
        # §16：四个分母必须一致；§8.4：受限/失败运行必须单列。两者由同一份
        # 计算产出，Layer 3B 的 B-FA-005/006 直接核对这里，不再另算一遍。
        "运行分母": _run_denominators(layout, results),
        # 本批实际生效的关键配置（评委网关、评委模型、钉模型、封顶值、单题窗口、
        # 每格机会数、超时门禁级别…）与配置文件来源。配置写进产物的唯一理由就是
        # 可追溯：分数能重算，配置改没改必须当场看得见。
        "配置": config.config_summary(),
    }
    # 多份题集合并后的去重痕迹。题号（``task_id``）是报告行、过程合同、动态 Gold
    # 共用的主键，重复的任务只能留一条；「我传了 60 题、报告里只有 55 题」如果查不到
    # 原因，就会被当成漏跑。这些键做成**扁平字符串**，两种报告（Excel 的
    # 09_版本与审计、HTML 的版本与诊断）各自遍历 diagnostics 时都会自动带出来，
    # 不必在两处再各写一遍渲染。
    diagnostics.update(_testset_trail(results))
    return diagnostics


def _testset_trail(results: EvalResults) -> list[tuple[str, str]]:
    """题集合并与去重的留痕：一题一行，外加三行汇总。

    去重本身是**静默会出事**的那类操作，所以去掉了哪一题、采用了哪一份、它还出现
    在哪几份里，逐条落盘。
    """
    questions = list((results.questions or {}).values())
    counts: dict[str, int] = {}
    for question in questions:
        name = question.source_testset or "未标注"
        counts[name] = counts.get(name, 0) + 1
    rows = [
        ("题集·份数", f"{len(counts)} 份"),
        ("题集·各卷题数", "；".join(f"{name} {n} 题" for name, n in counts.items()) or "未标注"),
        ("题集·去重后题数", f"{len(questions)} 题"),
    ]
    for item in TS.dedup_summary(questions):
        rows.append((
            f"题集·去重·{item['任务ID']}",
            f"采用 {item['采用来源']}；同一任务ID 还出现在 {item['重复出现在']}"
            "（跨题集同一任务只跑一次，判分沿用采用的那一份题面与权重）"
            f"；与采用版本的差异：{item['与采用版本的差异']}",
        ))
    return rows


def _intended_model(harness: str) -> str:
    """The model the batch pins this harness to, falling back to its default."""
    return config.HARNESS_MODEL_PIN.get(harness) or config.HARNESS_DEFAULT_MODEL.get(harness, "")


def _same_model(observed: str, intended: str) -> bool:
    """同一个后端模型？大小写、分隔符与**地区/日期后缀**都无关。

    网关、配置与价目表把同一个模型写成三套（``DeepSeek-V4.1-Flash`` /
    ``deepseek-v4.1-flash`` / ``deepseek-v4.1-flash-huoshan``，实测还有带日期
    后缀的 ``deepseek-v4-1-flash-260910``）。严格相等会给每次运行都报一处
    「与配置声明不一致」，把同一模型说成控制条件缺陷——先归一到统一名再比。
    """
    def norm(value: str) -> str:
        return re.sub(r"[\s_\-.]", "", config.canonical_model(value) or "").lower()

    return bool(intended) and norm(observed) == norm(intended)


def _same_model_family(observed: str, other: str) -> bool:
    """同一模型的两个写法？比 ``_same_model`` 宽一档：允许一方是另一方的**前缀**。

    网关回报的模型名常带日期或地区后缀——实测请求 ``deepseek-v4.1-flash-huoshan``、
    回报 ``deepseek-v4-1-flash-260910``（见 ``claude_trace_eval`` 的模型溯源一节），
    严格相等判不出「同源」。

    它**只用于警告**（动态 Gold 与被测平台是不是同款模型），不参与任何评分，
    也不参与控制条件那一栏的判定：判宽了的代价是一句多余的提示，判窄了的代价是
    「同源」这件事被静默放过——后者会让正确性系统性偏松而分数上看不出来。
    """
    def norm(value: str) -> str:
        return re.sub(r"[\s_\-.]", "", config.canonical_model(value) or "").lower()

    left, right = norm(observed), norm(other)
    if not left or not right:
        return False
    return left.startswith(right) or right.startswith(left)


def _control_conditions(results: EvalResults, frozen: Any) -> dict[str, Any]:
    """What each platform was actually served by, and where that contradicts us.

    Attribution is taken from the runner's own metadata where it exists.  The
    comparison is against the *pinned* model, which is what the batch asked
    for; a platform that answered on anything else is a control-condition
    defect a reviewer has to settle, not something the script may quietly
    resolve -- so it is surfaced here and left in the report.
    """
    observed: dict[str, dict[str, int]] = {}
    for record in results.records:
        label = (record.metrics.cost_model or "").strip() or "未标注"
        counts = observed.setdefault(record.harness, {})
        counts[label] = counts.get(label, 0) + 1

    mismatches = [
        {
            "平台": harness,
            "观测到": sorted(labels),
            "配置声明": _intended_model(harness),
        }
        for harness, labels in sorted(observed.items())
        if not all(_same_model(label, _intended_model(harness)) for label in labels)
    ]

    limitations = [
        {"id": item.get("id", ""), "text": item.get("text", "")}
        for item in (frozen.known_limitations.get("items") or [])
        if isinstance(item, dict)
    ]
    return {
        "各平台观测到的后端模型": observed,
        # 键集取「默认批次 ∪ 本批实际观测到的」：``--agents`` 显式点名一家没进默认
        # 批次的平台时，它只会出现在 observed 里，只遍历 HARNESSES 会把它漏掉。
        "配置声明": {h: _intended_model(h)
                     for h in dict.fromkeys([*config.HARNESSES, *observed])},
        "模型钉住": dict(config.HARNESS_MODEL_PIN),
        "与配置不一致": mismatches,
        "已知限制": limitations,
    }


def _dump(results: EvalResults, layout: Layout, *, prefix: str = "") -> None:
    """Freeze the scoring intermediates so the report can be re-derived.

    ``prefix`` 与其余门禁产物同一口径。它在这里尤其要紧：``eval_results.json``
    是 ``report``/``consistency``/``validity``/``adjudicate`` 按固定名读的**唯一**
    评分数据源，而 ``--prefix`` 的用法恰恰是"旁路验证跑在正式批次目录里"。不加前缀
    的话一次 ``all --mock-judge --prefix _MOCK`` 会把正式批次的数据源换成 mock 分，
    之后一次普通的 ``report`` 就会用真题集标签印出 mock 成绩。
    """
    layout.eval_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{prefix}_" if prefix else ""
    payload = {
        "batch_id": results.batch_id,
        "batch_as_of": results.batch_as_of,
        "generated_at": results.generated_at,
        "prompt_version": results.prompt_version,
        "judge_bindings": results.judge_bindings,
        "diagnostics": results.diagnostics,
        "notes": results.notes,
        "records": [
            {
                "run_id": r.run_id, "harness": r.harness, "task_id": r.task_id,
                "metrics": r.metrics.to_json(),
                "validator_dimensions": r.validator_dims,
                "judge_outputs": {k: v.to_json() for k, v in r.judge_outputs.items()},
                "consensus": {
                    k: {"dimension": k, "score": v.score,
                        "primary_score": v.primary_score,
                        "secondary_score": v.secondary_score,
                        "difference": v.difference, "rule": v.rule,
                        "mandatory_review": v.mandatory_review,
                        "review_reason": v.review_reason, "valid": v.valid}
                    for k, v in r.consensus.items()
                },
                "scores": {k: v.to_json() for k, v in r.scores.items()},
                "hardgates": [h.__dict__ for h in r.hardgates],
                "failure_profile": r.failure_profile,
            }
            for r in results.records
        ],
    }
    (layout.eval_dir / f"{stem}eval_results.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    (layout.eval_dir / f"{stem}platform_summary.json").write_text(
        json.dumps(results.perspectives, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )


# --------------------------------------------------------------------------
# Stage 3b: layer status + listwise aggregation
# --------------------------------------------------------------------------

#: 各层门禁产物的固定名。``--prefix`` 只把它们变成 ``<prefix>_<name>``，所以
#: 取用时要先按固定名找，再按后缀兜一次——旁路验证会用前缀，报告不该因此丢掉门禁。
LAYER_ARTIFACTS = {
    "layer3a": "layer3a_report.json",
    "layer2": "layer2_process_quality.json",
    "layer3b": "layer3b_report.json",
}


def _find_artifact(out_dir: Path, name: str, prefix: str = "") -> Path | None:
    """按「本次前缀 → 固定名 → 同后缀」的顺序找一个层门禁产物。

    带 ``--prefix`` 时先找 ``<prefix>_<name>``：同一个目录里两种产物可能并存
    （旁路验证跑在正式批次目录里），报告应当描述**本次**算出的那份——这和
    ``listwise`` 直接接收刚算出的 payload 是同一条道理。找不到再退回固定名，
    最后才按后缀兜一次，免得报告因为前缀而丢掉整个门禁栏。
    """
    if prefix:
        prefixed = out_dir / f"{prefix}_{name}"
        if prefixed.is_file():
            return prefixed
    fixed = out_dir / name
    if fixed.is_file():
        return fixed
    matches = sorted(out_dir.glob(f"*{Path(name).stem}{Path(name).suffix}"))
    return matches[0] if matches else None


def _load_json(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    try:
        payload = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _layer2_status(payload: Mapping[str, Any]) -> dict[str, Any]:
    rows = payload.get("results") or []
    efficiency = 0
    totals = 0
    for row in rows:
        dims = row.get("dimensions") or []
        if any(d.get("metric_id") == "L2_EFFICIENCY" and d.get("score_0_5") is not None
               for d in dims):
            efficiency += 1
        if row.get("overall_score_0_100") is not None:
            totals += 1
    return {
        "runs": len(rows),
        "scored_efficiency": efficiency,
        "totals": totals,
        # ``process_contract_available`` 现在的含义是「功能路径 T/P 的合同项齐全、可出分」。
        # **2026-10-26**：T 直接来自运行记录、P 来自题集必要工具，因此关键项收敛为
        # ``required_tools`` 一项；V/R 与节点/参数类项本轮**暂缓**（不挡出分），
        # 由 ``process_contract_deferred`` 单列。
        "process_contract_available": bool(payload.get("process_contract_available")),
        "process_contract_compiled": bool(payload.get("process_contract_compiled")),
        "process_contract_scoring_ready": int(payload.get("process_contract_scoring_ready") or 0),
        "process_contract_tasks": int(payload.get("process_contract_tasks") or 0),
        "process_contract_blocked_by": {
            str(item): int(count)
            for item, count in (payload.get("process_contract_blocked_by") or {}).items()
        },
        "process_contract_blocked_labels": _contract_blocked_labels(
            payload.get("process_contract_blocked_by") or {}
        ),
        "process_contract_deferred": {
            str(item): str(why)
            for item, why in (payload.get("process_contract_deferred") or {}).items()
        },
        "required_tools_frozen": int(payload.get("required_tools_frozen") or 0),
        "efficiency_cross_platform_comparable": bool(
            payload.get("efficiency_cross_platform_comparable")
        ),
        "efficiency_excluded_tasks": int(payload.get("efficiency_excluded_tasks") or 0),
        "efficiency_rankable": bool(payload.get("efficiency_rankable")),
        "efficiency_rankable_reason": str(payload.get("efficiency_rankable_reason") or ""),
        "trace_field_audit": dict(payload.get("trace_field_audit") or {}),
        "cost_comparable": bool(payload.get("cost_comparable")),
    }


def _contract_blocked_labels(blocked_by: Mapping[str, Any]) -> list[dict[str, Any]]:
    """把「缺哪一项、缺几道题」翻成中文名，报告直接可用。

    合同项的顺序取 :data:`process_contract.SCORING_CRITICAL_ITEMS` 的登记顺序，
    不按缺的题数排——报告的顺序应当稳定，否则每次补一列资产整张表都会重排。
    """
    from eval_suite.layer2 import process_contract as PC

    labels: list[dict[str, Any]] = []
    for item in PC.SCORING_CRITICAL_ITEMS:
        if item in blocked_by:
            labels.append({
                "item": item,
                "name_cn": PC.ITEM_REGISTRY.get(item, {}).get("name_cn", item),
                "tasks": int(blocked_by.get(item) or 0),
                "requirement": PC.ITEM_REGISTRY.get(item, {}).get("requirement", ""),
                # 补资产时要补哪几个字段：从 ``layers.EVIDENCE_GROUPS`` 现取，
                # 免得报告的清单和证据组定义各说一套。
                "evidence_fields": PC.evidence_fields(item),
            })
    return labels


def listwise_view(results: EvalResults, comparison: Mapping[str, Any]) -> dict[str, Any]:
    """把 Layer 1B 产物汇总成三平台对比视图。

    命令行摘要与报告调用同一个函数：两处各构造一次，迟早会在"用哪份映射还原平台名"
    上分叉，而分叉的表现是报告里的平台名与命令行不一致，不是报错。
    """
    return listwise.build_view(
        comparison,
        run_harness={r.run_id: r.harness for r in results.records},
        harnesses=sorted({r.harness for r in results.records}),
    )


def attach_layer_status(
    results: EvalResults,
    layout: Layout,
    *,
    comparison: Mapping[str, Any] | None = None,
    prefix: str = "",
    exclude_tasks: Iterable[str] = (),
    write_summary: bool = True,
) -> None:
    """把 Layer 1B 汇总与各层门禁挂到结果集，供报告并列展示（方案 §16）。

    三件事，都是**只读**的：

    1. **Layer 1B 汇总**：把逐题匿名比较收敛成「三平台一次对比」的计数结论
       （:mod:`eval_suite.layer1.listwise`），并回写一份 ``layer1b_summary.json`` 供
       机器消费。这是身份还原唯一允许发生的地方（§10.3）。
    2. **各层门禁**：Layer 3A 准入、Layer 2 过程、Layer 3B 可信性与发布门禁。
    3. 缺哪一层就把那一层留空，报告显示"未产出"。**不因** Layer 3B 记 HOLD 就
       不出报告——HOLD 正是报告要说的事（§14.3 的降级语义）。

    不改任何分。名次只用于排平台，不折算成分（§10.6）。

    ``comparison`` 允许调用方直接把刚算出来的 Layer 1B 产物传进来（``all`` 就是
    这样做的）：从磁盘按固定名重读，在 ``--prefix`` 这类旁路模式下会读到另一种
    前缀写的文件，而报告应当描述**本次**算出的那份。

    ``prefix`` 是本次运行的产物前缀（``--prefix``，默认空）。汇总文件跟着它命名，
    否则 ``all --prefix X`` 会拿 X 写的比较结果去覆盖固定名的
    ``layer1b_summary.json``——那是旁路验证在改正式产物，而不是在旁路验证。

    ``exclude_tasks`` 把这几道题从**各层明细**里一并摘掉，口径与
    ``EvalResults.records`` 相同（见 :mod:`eval_suite.report.task_exclusion`）：
    相对比较、一致性复核、逐维就绪都是直接读各自 JSON 的，只摘 records 会让这几页
    以「已剔除」的名义把那些题又列一遍。``write_summary=False`` 时不回写
    ``layer1b_summary.json``——过滤视图不该覆盖批次自己的汇总产物。
    """
    exclusion = TASK_EXC.Exclusion(
        frozenset(str(task) for task in exclude_tasks if str(task).strip()))
    out_dir = layout.eval_dir
    if comparison is None:
        comparison = _load_json(_find_artifact(out_dir, listwise.SOURCE_NAME, prefix))
    else:
        comparison = dict(comparison)
    comparison, _ = TASK_EXC.filter_comparison(comparison, exclusion)
    if comparison:
        view = listwise_view(results, comparison)
        results.listwise = view
        if write_summary:
            listwise.write_summary(view, out_dir, prefix=prefix)
    else:
        results.listwise = {}

    admission = _load_json(_find_artifact(out_dir, LAYER_ARTIFACTS["layer3a"], prefix))
    process = _load_json(_find_artifact(out_dir, LAYER_ARTIFACTS["layer2"], prefix))
    gate = _load_json(_find_artifact(out_dir, LAYER_ARTIFACTS["layer3b"], prefix))
    # 逐运行的准入明细按运行摘；批级检查（run_id/task_id 为空）留着——见
    # ``task_exclusion.filter_layer3a``。
    admission, _ = TASK_EXC.filter_layer3a(admission, exclusion)
    summary = gate.get("summary") or {}

    # Layer 1C 一致性复核产物：报告里要有一张「相对比较与绝对评分一致性复核」表
    # （方案 §11 的人审入口），数据就取自这里。缺了就留空，报告显示"未产出"。
    consistency, _ = TASK_EXC.filter_consistency(
        _load_json(_find_artifact(out_dir, "layer1c_consistency.json", prefix)) or {},
        exclusion)
    results.consistency = consistency

    results.layer_status = {
        "layer3a": {
            "batch_readiness": str(admission.get("batch_readiness") or ""),
            "allows_formal_scoring": bool(admission.get("allows_formal_scoring")),
            "allows_internal_trial": bool(admission.get("allows_internal_trial")),
        } if admission else {},
        "layer2": _layer2_status(process) if process else {},
        "layer3b": {
            "overall": str(summary.get("overall") or ""),
            "critical_not_valid": list(summary.get("critical_not_valid") or []),
            "families": dict(summary.get("families_by_status") or {}),
            "release": dict(gate.get("release") or {}),
        } if gate else {},
        # 完整产物**只读**挂载（用户第 5 项）：上面三个摘要字典是给「01_发布摘要」
        # 这类一句结论的地方用的，回答不了「某一维为什么不出分」；报告要按
        # 方案 §16 把 Layer 2 过程画像与 Layer 3 有效性状态单独成表/成页，就得
        # 拿得到逐 run×维分、逐条准入检查与十类可信性检查的原始记录。
        # 挂载的是读盘快照，不改任何分，也不参与任何计算。
        "layer2_detail": dict(process or {}),
        "layer3a_detail": dict(admission or {}),
        "layer3b_detail": dict(gate or {}),
    }


# --------------------------------------------------------------------------
# Stage 4: report
# --------------------------------------------------------------------------

def report_prefix() -> str:
    """报告文件名的题集标签，取自配置里的测试集文件名。

    原来这里硬编码 ``"SMOKE12"``：换一个测试集跑出来的报告仍然叫 ``SMOKE12-…``，
    名字在骗人。跟着 ``config.TEST_SET_XLSX`` 走，换题集就换标签；`--prefix` 可显式覆盖。

    多份题集合并时取「首份题集的 stem + 份数」，例如
    ``ARCH第二轮30题…第1卷_等2份``：文件名里既看得出是哪一拼，也看得出拼了几份，
    而不会只显示第一份、让人以为只跑了一份。
    """
    try:
        paths = list(config.TEST_SET_XLSX_LIST)
        stem = Path(paths[0]).stem
    except Exception:
        return "batch"
    stem = stem or "batch"
    if len(paths) > 1:
        return f"{stem}_等{len(paths)}份"
    return stem


def write_reports(
    results: EvalResults,
    layout: Layout,
    *,
    prefix: str = "",
    comparison: Mapping[str, Any] | None = None,
    exclude_tasks: Iterable[str] = (),
) -> dict[str, str]:
    """写 Excel 与 HTML 报告。

    调用前先把 Layer 1B 汇总与各层门禁挂到结果集（:func:`attach_layer_status`）：
    报告要并列展示绝对评分、多答案相对优势与发布门禁（§16），而这些产物在
    ``all`` 里比逐条判分**晚**才生成。挂载发生在写盘之前，所以两个报告看到的是
    同一份视图；顺序反过来（先写报告再汇总）会让报告永远停在"没有 listwise"。
    """
    from eval_suite.report.report_excel import write_workbook
    from eval_suite.report.report_html import write_html

    # 两个前缀各管一段，不能混用：报告文件名缺省要带题集标签（否则换题集还是
    # 老名字），而 ``05_evaluation`` 的门禁产物缺省必须是固定名——旁路和正式
    # 批次共用一份目录时，用题集标签去写中间产物等于每次都在改正式文件名。
    label = (prefix or report_prefix()).strip("-") or "batch"
    artifact_prefix = (prefix or "").strip("-")
    if not results.evidence:
        results.evidence = build_evidence(results.records)
    # 交付物索引要靠它把本代报告与同目录的旧一代/换题集报告分开。
    # 生成的文件名已经过 ASCII slug 处理，这里必须与它保持一致。
    results.diagnostics["报告前缀"] = NAMING.report_stem(label, results.batch_id)
    # 剔除视图**不回写** ``layer1b_summary.json``：那是批次自己的汇总产物，
    # 它该描述整批；拿过滤后的 56 题视图覆盖它，下一份做全批的报告就会读到
    # 一份少了 6 道题的汇总，而文件名、题集标签全都对得上，看不出来。
    attach_layer_status(results, layout, comparison=comparison,
                        prefix=artifact_prefix, exclude_tasks=exclude_tasks,
                        write_summary=not bool(list(exclude_tasks)))
    # 单份工作簿：P0/P1/P2 全在里面（随视角变化的页按「视角」列堆三块）。
    # 不再按视角拆成「（审阅一结果明细）」+「（审阅二结果明细）」两份——两份文件
    # 加一份 HTML 三边各说各话时，读者没法判断该信哪一个。
    workbook = write_workbook(results, layout.reports, prefix=label)
    # 交付文件名统一从 naming 取：``Agent_Harness_Eval_<题集>_<批次>_main_report.html``。
    html_path = write_html(results, layout.reports / NAMING.report_name(
        label, results.batch_id, NAMING.KIND_MAIN, ".html"))
    three_view = write_three_view_html(results, layout, label)
    return {
        "workbooks": [str(workbook)],
        "html": str(html_path),
        "three_view_html": str(three_view) if three_view else "",
    }


def write_three_view_html(results: EvalResults, layout: Layout, label: str) -> Path | None:
    """P0 / P1 / P2 三视角 HTML（「测评优化事项汇总」第 2 条）。

    与主报告**并列**产出，不是替换主报告：主报告里既有按冻结口径（审阅一／
    审阅二）出具的平台列，也有内嵌的三视角页签；这份独立文件只是把同样的
    P0 / P1 / P2 口径单独展开成一份可单独传阅的报告。口径为：

      * P0 = 平台自身适用且可评的全部维度（条件性自身评价）；
      * P1 = 同题三平台**共同**可评维度（横向可比）；
      * P2 = P1 的共同维度上再去掉执行效率；
      * 三视角统一扣除 TFP 任务级失败补跑扣分（方案 §5，参数 λ / Dmax 未冻结）。

    人工修正表**不在这里自动套用**：自动版只读本批自己的评分网格，人工修订口径
    请走 ``manual-report`` / ``tri-report``（那两个子命令会先 apply 人工修正再重算）。
    三视角报告是附加产物，生成失败不许把主报告链路带崩，所以整段包在 try 里。
    """
    try:
        from eval_suite.report import manual_fixes as MF
        from eval_suite.report import report_three_views as RH3
        from eval_suite.report import three_views as TV

        model = TV.build_model(results, MF.load([]))
        out = layout.reports / NAMING.report_name(
            label, results.batch_id, NAMING.KIND_THREE_VIEWS, ".html")
        RH3.write_html(model, out)
        return out
    except Exception as exc:  # noqa: BLE001 - 附加产物，绝不允许带崩主链路
        print(f"  ⚠ 三视角报告生成失败（不影响主报告）：{exc}")
        return None


# --------------------------------------------------------------------------
# Convenience
# --------------------------------------------------------------------------

def prepare_questions(per_round: int = 0) -> list[Question]:
    questions = load_questions()
    return select_sample(questions, per_round) if per_round else questions


def compile_all_for_readback(
    questions: dict[str, Question] | Sequence[Question],
) -> tuple[dict[str, TaskBundle], dict[str, Any]]:
    """Re-derive the bundles without writing them, for report regeneration.

    Deterministic, so it reproduces byte-identical bundles from the same
    question set -- which is what makes a frozen ``eval_out/<ts>/`` directory
    sufficient to rebuild a report.
    """
    return compile_all(questions.values() if isinstance(questions, dict) else questions)


#: 冻结进 ``01_traces`` 的源题集清单。**这份清单记的是顺序**，不是内容。
TEST_SET_MANIFEST = "testset_manifest.json"


def _same_file(left: Path, right: Path) -> bool:
    """两个路径是否指向同一个文件（含大小写/短名/相对路径的同一份）。"""
    try:
        return left.exists() and right.exists() and os.path.samefile(left, right)
    except OSError:
        return False


def freeze_batch_inputs(
    layout: Layout, questions: Sequence[Question],
    selection: Mapping[str, Any] | None = None,
) -> None:
    """把**每一份**源题集工作簿复制到产物目录，让一批自带出处。

    多份题集合并时逐份复制：只留第一份会让"这批用了哪几本书"无法从产物回答，
    而报告里的任务ID 又分不出它们来自哪一本。

    ``selection`` 记的是这一批**怎么从题池里取出这几题**（``--sample-random``
    的种子与抽中的原始题号，见 ``run_harness_eval._select``）。题号取完子集一律
    重排成 1..N，只留重排后的号，事后拿报告去问「真的随机了吗」是答不出来的。
    """
    #
    # 复制完再写一份 :data:`TEST_SET_MANIFEST` 记下**顺序**。顺序是产物的一部分：
    # 合并去重是「先出现的那份为准」，同一道题在两本书里都有时，谁在前谁说了算
    # （题面、九维权重、必有数据工具都跟着走）。按目录里的 xlsx 反推顺序（glob
    # 按文件名排）会得到另一个顺序，于是「同一批」复核一遍就可能换了那份题面与
    # 权重——清单把这件事钉住，见 ``run_harness_eval._frozen_test_sets``。
    frozen: list[str] = []
    manifest_path = layout.traces / TEST_SET_MANIFEST
    prior: dict[str, Any] = {}
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            prior = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            prior = {}
    # 分批跑 trace：题集清单**累加**而不是覆盖，顺序是「先出现的在前」。顺序在这里
    # 是硬语义（同一道题在多份题集里出现时，先出现的那份决定题面、九维权重与必有数据工具），
    # 所以第二批的题集一律**追加**在后面、不重排——重排会让同一批次前后两次复核算出不同的题面版本。
    for name in (prior.get("files") or []):
        if isinstance(name, str) and name and name not in frozen:
            frozen.append(name)
    for source in config.TEST_SET_XLSX_LIST:
        source = Path(source)
        if not source.exists():
            continue
        target = layout.traces / source.name
        # 复用旧批次（``--run-dir``）时，若那份批次早于冻结清单，题集清单会退回「扫目录里的 xlsx」，源就等于目标。
        # Windows 上 copy 到自身会抛 WinError 32（「另一个程序正在使用此文件」），看着像权限或占用问题，其实只是自拷；内容本来就一致，跳过即可。
        if not _same_file(source, target):
            shutil.copy2(source, target)
        if source.name not in frozen:
            frozen.append(source.name)
    manifest_path.write_text(
        json.dumps({
            "schema_version": "harness-testset-manifest/1.0.0",
            "batch_id": layout.batch_id,
            "files": frozen,
            # 抽样记录跟着**当初那一批**：分批追加题集之后，原来那条「随机抽了哪几题」
            # 仍然描述第一批的选择，不该被后面的调用抹掉。
            "selection": (
                dict(selection) if selection else prior.get("selection")
            ),
        }, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def expected_mode(task_spec: Mapping[str, Any]) -> str:
    """从 ``contract.task_specs.<tid>`` 取 ``expected_mode``（Direct / Dynamic）。

    ``expected_mode`` 挂在功能路径那条规则的 ``expected_mode`` 字段上，规则 ID 形如
    ``VAL-<tid>-FUNCTIONAL_PATH``。**按维度前缀匹配而不是按写死的规则 ID 匹配**：
    题号变了、规则 ID 跟着变，写死会让 Planning 诊断静默退回"非 Dynamic"。
    """
    rules = task_spec.get("rules") or {}
    for rule_id, rule in rules.items():
        if "FUNCTIONAL_PATH" in str(rule_id).upper():
            if rule.get("expected_mode"):
                return str(rule["expected_mode"])
    for rule in rules.values():
        if str(rule.get("dimension", "")).lower() in ("functional_path", "L2_FUNCTIONAL_PATH"):
            if rule.get("expected_mode"):
                return str(rule["expected_mode"])
    return ""


def _trace_field_audit(runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """把逐条 runlog 的 P0/P1/P2 字段就绪表汇成批次级的采集覆盖率。

    Layer 2 方案第五节列了「应该采到哪些字段」，第七节第 2 步要求先抽一条真实
    Trace 核一下它们是否真的存在。这个函数把那张表跑满整个批次，回答的是
    **采集事实**：哪些字段一条都没有、哪一维因此没证据。它与「Agent 有没有照做」
    是两件事——缺 ``steps`` 不代表没走步骤，所以这里只出现在"为什么不出分"的
    栏目里，不进任何分数。
    """
    from eval_suite.layer2 import process_contract as PC

    if not runs:
        return {}
    order: list[str] = []
    info: dict[str, dict[str, Any]] = {}
    present = Counter()
    total = Counter()
    blocked_runs: dict[str, int] = {}
    for run in runs:
        report = PC.audit_fields(run)
        for row in report["fields"]:
            field = str(row["field"])
            if field not in info:
                order.append(field)
                info[field] = {
                    "field": field,
                    "priority": row["priority"],
                    "purpose": row["purpose"],
                    "blocks": list(row["blocks"] or []),
                }
            total[field] += 1
            total[row["priority"]] += 1
            if row["present"]:
                present[field] += 1
                present[row["priority"]] += 1
        for dim in report["blocked_dimensions"]:
            blocked_runs[dim] = blocked_runs.get(dim, 0) + 1

    fields = [
        {**info[field],
         "present_runs": present[field],
         "total_runs": total[field],
         "coverage": round(present[field] / total[field], 4)}
        for field in order
    ]
    return {
        "runs": len(runs),
        "fields": fields,
        "missing_fields": [f["field"] for f in fields if f["coverage"] < 1.0],
        "coverage_by_priority": {
            priority: round(present[priority] / total[priority], 4)
            for priority in ("P0", "P1", "P2") if total[priority]
        },
        "blocked_dimensions": blocked_runs,
    }


def _rerun_map(layout: Layout) -> dict[tuple[str, str], dict[str, Any]]:
    """本批的重跑记录，键 ``(平台, 任务ID)``。

    来源是 ``01_traces/batch_report.json`` 的 ``rerun.cells``——那是补跑当场写下的
    事实（触发原因、补跑次数、是否可用、多烧掉的秒数），不是事后从分数反推的。
    任务ID 由补跑时的 ``Question`` 带进来，所以这里不需要再拿题号去查题集：
    ``process`` 单独重跑（只有 ``--run-dir``）时也建得出这张表。
    """
    path = layout.traces / "batch_report.json"
    if not path.exists():
        return {}
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    cells = ((report.get("rerun") or {}).get("cells") or {})
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for key, info in cells.items():
        if not isinstance(info, Mapping):
            continue
        harness = str(info.get("harness") or key.split(".")[0])
        task_id = str(info.get("task_id") or "")
        if task_id:
            out[(harness, task_id)] = dict(info)
    return out


def _process_inputs(layout: Layout, contract: Mapping[str, Any]) -> dict[str, Any]:
    """Layer 2 打分的全部确定性输入（不联网、不读任何分数）。"""
    budgets: dict[str, dict] = {}
    budget_dir = layout.compile_dir / "efficiency_budgets"
    if budget_dir.is_dir():
        for path in sorted(budget_dir.glob("*.json")):
            budgets[path.stem] = json.loads(path.read_text("utf-8"))

    tasks = {
        task_id: {"expected_mode": expected_mode(spec)}
        for task_id, spec in (contract.get("task_specs") or {}).items()
    }
    return {
        "budgets": budgets,
        "tasks": tasks,
        "process_contract": PC.load_contract(layout.compile_dir / PC.FILE_NAME),
        "reruns": _rerun_map(layout),
    }


def compute_process_qualities(
    layout: Layout, runlogs: Sequence[Mapping[str, Any]],
    contract: Mapping[str, Any], *, cost_comparable: bool = False,
) -> tuple[list[Any], dict[str, Any]]:
    """逐运行的 Layer 2 过程结论 + 过程合同，``evaluate`` 与 ``process`` 共用。

    **这是九维里 L2 三行的唯一分数来源。** Layer 1A 的 Judge 同样会给这三行打
    0—5 分，但那是诊断（方案 §4「Validator＋诊断 Judge」）——两处各留一个分，
    读者就会以为同一维度被算了两次。所以评分阶段先算这一份，再交给
    :func:`scoring.build_dimension_scores` 作为 ``process_dimensions``。
    """
    from eval_suite.layer2 import process_quality as PQ

    inputs = _process_inputs(layout, contract)
    qualities = list(PQ.score_runs(
        list(runlogs), contract=contract, budgets=inputs["budgets"],
        tasks=inputs["tasks"], cost_comparable=cost_comparable,
        process_contract=inputs["process_contract"], reruns=inputs["reruns"],
    ))
    return qualities, inputs["process_contract"]


def evaluate_process_quality(
    layout: Layout, *, cost_comparable: bool = False, prefix: str = "layer2",
    out_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Layer 2 过程质量阶段（方案 §12），供 ``all`` 与 ``process`` 子命令共用。

    只读 ``03_compiled_assets`` 与 ``04_runlogs``。返回一份给控制台用的摘要，
    完整结果落在 ``05_evaluation/<prefix>_process_quality.json``。

    与 :func:`evaluate` 的分工：过程分**不得**拿去补偿 Layer 1 的答案分
    （§12.6），但它会与**同一 L2 维度**的 Judge 分合成该维度的唯一最终分
    （见 :func:`scoring.build_dimension_scores`）。本函数只负责把过程引擎的
    原始结论算出来并落盘，合成分在评分阶段做。
    """
    runlogs_path = layout.runlogs / "runlogs.jsonl"
    contract_path = layout.compile_dir / "contract.json"
    from eval_suite.layer2 import process_quality as PQ

    missing = [
        name for name, path in (
            ("04_runlogs/runlogs.jsonl", runlogs_path),
            ("03_compiled_assets/contract.json", contract_path),
        ) if not path.exists()
    ]
    if missing:
        raise SystemExit(f"缺少过程质量输入：{'、'.join(missing)}；请先执行 compile 与 batch")

    runlogs = [
        json.loads(line)
        for line in runlogs_path.read_text("utf-8").splitlines()
        if line.strip()
    ]
    contract = json.loads(contract_path.read_text("utf-8"))

    # 与评分阶段同一个函数：``all`` 与 ``process`` 不会跑出两份不一样的 Layer 2。
    qualities, process_contract = compute_process_qualities(
        layout, runlogs, contract, cost_comparable=cost_comparable,
    )
    contract_tasks = process_contract.get("tasks") or {}
    contract_summary = process_contract.get("summary") or {}
    comparabilities = [
        ((entry.get("efficiency_comparability") or {}).get("value") or {})
        for entry in contract_tasks.values()
    ]
    comparable = bool(comparabilities) and all(
        bool(c.get("cross_platform_comparable")) for c in comparabilities
    )

    # 重跑记录进 Layer 2：「验证与恢复」按它给 R 信用，「执行效率」把补跑多烧的
    # 墙钟并进分母。两处都只读这份事实，不各自再判一次「该不该重跑」。
    reruns = _rerun_map(layout)

    efficiency = [
        dim["score_0_5"]
        for quality in qualities
        for dim in quality.dimensions
        if dim["metric_id"] == "L2_EFFICIENCY" and dim["score_0_5"] is not None
    ]
    payload = {
        "layer": 2,
        "batch_id": layout.batch_id,
        "weights_provenance": PQ.WEIGHTS_PROVENANCE,
        # 三个字段各说一件事，别合并：文件在不在、能不能出分、缺什么。
        "process_contract_compiled": bool(process_contract),
        "process_contract_available": bool(contract_summary.get("scoring_ready")),
        "process_contract_scoring_ready": int(contract_summary.get("scoring_ready") or 0),
        "process_contract_tasks": int(contract_summary.get("tasks") or 0),
        "process_contract_blocked_by": dict(contract_summary.get("blocked_by_item") or {}),
        # 本轮暂缓的合同项（登记但**不挡**功能路径出分）+ 必要工具冻结题数。
        "process_contract_deferred": dict(contract_summary.get("deferred_items") or {}),
        "required_tools_frozen": int(contract_summary.get("required_tools_frozen") or 0),
        # §12.4 环境可比门：只有**每一道题**都说可比才算可比；unknown 不算。
        "efficiency_cross_platform_comparable": comparable,
        "efficiency_excluded_tasks": int(contract_summary.get("efficiency_excluded") or 0),
        # 效率排名恒不可用：第二道门（结果质量）不在本模块评估，所以即使环境
        # 可比也不给排名，理由一并带走，免得报告各写一句。
        "efficiency_rankable": False,
        "efficiency_rankable_reason": (
            PQ.EFFICIENCY_NOT_CROSS_PLATFORM_COMPARABLE if not comparable
            else PQ.QUALITY_FLOOR_NOT_EVALUATED
        ),
        "cost_comparable": cost_comparable,
        "metric_basis": contract.get("efficiency_metric_basis"),
        "process_contract": {
            "schema_version": process_contract.get("schema_version"),
            "generated_at": process_contract.get("generated_at"),
            "asset": process_contract.get("asset"),
            "summary": dict(contract_summary),
            "scoring_critical_items": list(process_contract.get("scoring_critical_items") or []),
            "item_registry": dict(process_contract.get("item_registry") or {}),
            "tasks": contract_tasks,
        },
        "trace_field_audit": _trace_field_audit(runlogs),
        "rerun": {
            "cells": len(reruns),
            "recovered": sum(1 for info in reruns.values() if info.get("recovered")),
            "credit_approved": config.RERUN_RECOVERY_CREDIT_APPROVED,
            "credit_table": dict(config.RERUN_RECOVERY_CREDIT),
            "detail": {
                f"{harness}.{task_id}": info
                for (harness, task_id), info in sorted(reruns.items())
            },
        },
        "results": [q.to_json() for q in qualities],
    }
    target = Path(out_dir) if out_dir else layout.eval_dir
    target.mkdir(parents=True, exist_ok=True)
    dest = target / f"{prefix}_process_quality.json"
    dest.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "runs": len(qualities),
        "scored_efficiency": len(efficiency),
        "totals": sum(1 for q in qualities if q.overall_score_0_100 is not None),
        "planning_status": sorted({q.planning["status"] for q in qualities}),
        "notes": list(qualities[0].notes) if qualities else [],
        "path": str(dest),
        "qualities": qualities,
        "process_contract": process_contract,
        "trace_field_audit": payload["trace_field_audit"],
        "efficiency_cross_platform_comparable": comparable,
    }


# --------------------------------------------------------------------------
# Selftest
# --------------------------------------------------------------------------

def selftest() -> list[str]:
    """跑批侧的门禁口径自检：不联网、不读批次产物。

    只覆盖「跑满次数仍超时」这一条的**判据边界**。它值得单测，因为这条规则的
    触发条件全在 ``batch_report.json`` 里，而报告作者看到的既不是派发日志也不是
    状态串——判据一旦写宽，报告会把"答得短"也算成"答不出来"；写窄，则三次都
    交不出东西的格子会被当成普通"不可评"静默拿掉。两边都是看不出来的错。
    """
    problems: list[str] = []

    def expect(condition: bool, message: str) -> None:
        if not condition:
            problems.append(message)

    def record(**rerun: Any) -> RunRecord:
        profile: dict[str, Any] = {"rerun": rerun} if rerun else {}
        return RunRecord(
            run_id="R-1", harness="OpenClaw-Codex", task_id="T-1",
            runlog={"status": "超时"},
            metrics=RunMetrics(run_id="R-1", harness="OpenClaw-Codex", task_id="T-1"),
            failure_profile=profile,
        )

    full = {"dispatches": config.MAX_CELL_ATTEMPTS, "action": "still_bad",
            "final_state": "状态「超时」", "task_id": "T-1"}
    expect(attempts_exhausted(full, "超时") is True,
           "跑满次数仍超时的判据在纯字典形态下不成立（终端横幅与记录会各说一套）")
    expect(attempts_exhausted(None, "超时") is False, "没有重跑记录却判成跑满次数")

    # 派发次数是跨调用累计的。这里连点三次同一格：首发（无记录）→ 1 次补跑 →
    # 2 次补跑，最终必须正好等于「每格最多发几次」。差一次就会让 HardGate 判据
    # 要么提前触发（冤枉只跑过两次的格子），要么永远不触发（3 次白跑）。
    cell = None
    for _ in range(config.MAX_CELL_ATTEMPTS - 1):
        cell = {"dispatches": next_dispatches(cell)}
    expect(cell == {"dispatches": config.MAX_CELL_ATTEMPTS},
           f"跨调用累计的派发次数不对：{cell}")
    expect(next_dispatches({"dispatches": "坏值"}) == 2,
           "派发次数读不出时没有退回到「首发 + 本次补跑」")
    expect(exhausted_attempts_gate(record(**full)) is not None,
           "跑满次数仍超时的格子没有触发确定性门禁")
    expect(exhausted_attempts_gate(record()) is None,
           "没有重跑记录的普通运行被误判成跑满次数")
    # 次数必须**从配置推**，不能写死 2：``[trace] max_attempts`` 一改（现在是 2，
    # 即 1 次首发 + 1 次补跑），写死的 2 就正好落在上限上，会把这条测试误报成失败。
    expect(exhausted_attempts_gate(
        record(**{**full, "dispatches": config.MAX_CELL_ATTEMPTS - 1})) is None,
        f"只跑 {(config.MAX_CELL_ATTEMPTS - 1)} 次的格子就触发了门禁")
    expect(exhausted_attempts_gate(record(**{**full, "action": "promoted"})) is None,
           "补跑已经转好的格子仍然被门禁抓住")
    # 「跑起来了但答得差」不是这条规则要处理的事：那该由 Judge 按维度扣分。
    bad_answer = record(**full)
    bad_answer.runlog["status"] = "完成"
    expect(exhausted_attempts_gate(bad_answer) is None,
           "正常完成（状态非超时）的格子被这条超时规则抓住")

    # 外部资源不可用（网关余额不足 code=100019）**不是作答失败**：这一格一次都
    # 没走到模型（assistant 正文为空、token 全 0）。三件事必须同时成立，缺一条就会
    # 把「账户没充钱」的账记到平台头上——若按普通失败处理，它会跑满次数后被 P0
    # 封顶记 0 分，直接把该平台的排名读错。
    deferred_status = "上游失败(网关余额不足)"
    expect(status_is_deferred(deferred_status) is True,
           "「余额不足」没被认成外部资源不可用")
    expect(status_is_deferred("超时") is False, "「超时」被误认成资源问题")
    expect(status_is_ok(deferred_status) is False,
           "「余额不足」被当成了正常产出，会去粉饰成功率")
    expect(attempts_exhausted({**full, "dispatches": 99}, deferred_status) is False,
           "余额不足的格子被「跑满次数仍答不出来」的封顶门禁抓住了")
    expect(attempts_exhausted(full, "超时") is True,
           "普通超时格子被 deferred 判据误放行，封顶门禁失效")
    ok_deferred, why_deferred = _cell_health(
        Path("__不需要真实分片__.xlsx"), "OpenClaw-Codex", 1,
        TraceRow(index=1, question="Q", status=deferred_status), None)
    expect(ok_deferred is False and "充值后必须补跑" in why_deferred,
           f"余额不足的格子没被判成「要补跑但不进失败口径」：{why_deferred!r}")
    ok_normal, why_normal = _cell_health(
        Path("__不需要真实分片__.xlsx"), "OpenClaw-Codex", 1,
        TraceRow(index=1, question="Q", status="超时"), None)
    expect(ok_normal is False and "充值后必须补跑" not in why_normal,
           f"普通失败格子的判据被 deferred 分支改写了：{why_normal!r}")
    # 缺口全是外部资源不可用时，补跑**不能**把同题跑好的几家跟着重买一遍：那三家
    # 已经在原窗口答完，重买换不回可比，只是白烧预算（见 ``_repair_members``）。
    all_four = ["OpenClaw-Codex", "Claude", "DSH", "Codex"]
    expect(_repair_members(1, {1: {"OpenClaw-Codex": deferred_status}}, all_four, True) == {"OpenClaw-Codex": 1},
           "余额题补跑时把同题跑好的另几家也重买了一遍")
    expect(_repair_members(1, {1: {"OpenClaw-Codex": deferred_status, "Claude": "超时"}},
                           all_four, True) == {h: 1 for h in all_four},
           "同题只要有一格是真失败，整题重发就被缩成按格补，可比性被改掉")
    expect(_repair_members(1, {1: {"OpenClaw-Codex": deferred_status}}, ["OpenClaw-Codex", "Claude"], False)
           == {"OpenClaw-Codex": 1},
           "cell 范围下余额题没按格补")

    # 跑批环境/配置不可用（网关不认钉住的模型名）与余额不足是**同一个口径**：
    # 20261027-130211 实测那批 Claude 就是被它拖垮的——5 秒错误终止被当成平台失败，
    # 同题另外三家陪着重发 723 秒，动态 Gold 也取不到。见 metrics.status_is_config_fault。
    cfg_status = "配置错误(模型不可用)"
    expect(status_is_config_fault(cfg_status) is True,
           "「配置错误(模型不可用)」没被认成跑批配置问题")
    expect(status_is_config_fault("超时") is False, "「超时」被误认成配置问题")
    expect(status_is_deferred(cfg_status) is False,
           "配置问题被混进了余额类（两者的处置动作不同：改配置 vs 充值）")
    expect(status_is_external_fault(cfg_status) is True
           and status_is_external_fault(deferred_status) is True,
           "外部原因总口径没有同时覆盖余额不足与配置不可用")
    expect(status_is_ok(cfg_status) is False,
           "配置问题被当成了正常产出，会去粉饰成功率")
    expect(attempts_exhausted({**full, "dispatches": 99}, cfg_status) is False,
           "配置问题的格子被「跑满次数仍答不出来」的封顶门禁抓住了")
    ok_cfg, why_cfg = _cell_health(
        Path("__不需要真实分片__.xlsx"), "Claude", 1,
        TraceRow(index=1, question="Q", status=cfg_status), None)
    expect(ok_cfg is False and "修好后必须补跑" in why_cfg,
           f"配置问题的格子没被判成「要补跑但不进失败口径」：{why_cfg!r}")
    expect(_repair_members(1, {1: {config.GOLD_HARNESS: cfg_status}}, all_four, True)
           == {config.GOLD_HARNESS: 1},
           "配置问题补跑时把同题跑好的另几家也重买了一遍")

    # Gold 生成者失败**只补它自己**（用户 2026-10-27 要求）：它是四个 runner 里最慢的，
    # 为它把三家被评测平台重跑一遍就是拿最慢的那个乘四倍。被评测平台只要有一家坏了，
    # 仍然整题重发——那种情况下三家得落在同一条时间线上。
    gold = config.GOLD_HARNESS
    was_gold_enabled = config.GOLD_ENABLED
    try:
        # 默认关闭动态 Gold 时，同名的平台只是普通被测平台，不能享受 Gold 的
        # 「只补自己」例外；否则会悄悄绕过整题重发的一致性要求。
        config.set_gold_enabled(False)
        expect(_repair_members(1, {1: {gold: "超时"}}, all_four, True)
               == {h: 1 for h in all_four},
               "动态 Gold 未启用时，同名平台失败却没有整题重发")

        config.set_gold_enabled(True)
        expect(_repair_members(1, {1: {gold: "超时"}}, all_four, True) == {gold: 1},
               "只有 Gold 生成者失败时，其余三家被一起重跑了")
        expect(_repair_members(1, {1: {gold: "超时"}}, [gold], True) == {gold: 1},
               "只有 Gold 一家可跑时，它的补跑被吞掉了")
        for other in ("OpenClaw-Codex", "Codex", "DSH"):
            expect(_repair_members(1, {1: {other: "超时"}}, all_four, True)
                   == {h: 1 for h in all_four},
                   f"被评测平台 {other} 失败时没有整题重发（可比性被改掉）")
        expect(_repair_members(1, {1: {gold: "超时", "OpenClaw-Codex": "超时"}}, all_four, True)
               == {h: 1 for h in all_four},
               "Gold 与某个被评测平台同时失败时没有整题重发")
    finally:
        config.set_gold_enabled(was_gold_enabled)
    # 门禁必须带上它凭什么这么判：派发次数与最终状态都要能逐条追溯。
    finding = exhausted_attempts_gate(record(**full))
    expect(finding is not None and finding.deterministic is True,
           "确定性门禁没有打上 deterministic 标记——报告会把它写成 Judge 候选")
    expect(finding is not None and str(config.MAX_CELL_ATTEMPTS) in finding.evidence,
           "门禁证据里没有派发次数，报告读者无法自行复核")
    expect(finding is not None and finding.level == config.HARDGATE_TIMEOUT_LEVEL,
           f"门禁级别与配置不一致：{finding and finding.level}")

    # 目录名迁移：新批次只写 ASCII 目录；旧批次（2026-12 之前）只有中文目录名，
    # ``--run-dir`` 续跑时必须还能读到它们，否则会得到一个空目录、静默读不到产物。
    import tempfile as _tempfile
    with _tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        legacy = root / "05_评测中间结果"
        legacy.mkdir()
        old = Layout(root=root, batch_id="B")
        expect(old.eval_dir == legacy, "旧批次的中文目录没有被识别")
        expect(old.reports == root / "06_reports",
               "缺失目录没有回退到新的 ASCII 名")
        (root / "05_evaluation").mkdir()
        expect(old.eval_dir == root / "05_evaluation",
               "ASCII 目录与历史目录并存时没有优先 ASCII")
    return problems
