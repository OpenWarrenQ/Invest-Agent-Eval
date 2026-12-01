#!/usr/bin/env python
"""invest-agent-eval 命令行入口。

推荐用法::

    python -m eval_suite selftest
    python -m eval_suite compile --sample 3
    python -m eval_suite all --sample 3
    python -m eval_suite all --sample 0                  # 全量题集
    python -m eval_suite all --sample-random 3 --sample-seed 42

仓库根的 ``run_harness_eval.py`` 仍然保留，作为等价的兼容入口::

    python run_harness_eval.py all --sample 3

``--run-dir`` 指向已有的 ``eval_out/<批次>/`` 目录时，可以只重跑后续阶段；
例如 ``report`` 能完全基于已冻结的 trace 重新出报告，不再调用任何模型。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# 显式指定的配置文件（``--config`` / ``HARNESS_EVAL_CONFIG``）读不到时，
# ``eval_suite.core.config`` 在 **import 阶段**就会抛 ``ConfigError`` —— 那时还没有
# 命令行解析、也没有批次日志，所以先在这里接住，给一条看得懂的错，而不是一串 traceback。
from eval_suite.core.settings import ConfigError as _ConfigError  # noqa: E402


try:
    from eval_suite.layer3 import admission as A  # noqa: E402
    from eval_suite.core import audit_log as ALOG  # noqa: E402
    from eval_suite.layer3 import adjudication as ADJ  # noqa: E402
    from eval_suite.layer1 import comparison as C  # noqa: E402
    from eval_suite.layer1 import consistency as CS  # noqa: E402
    from eval_suite.core import config  # noqa: E402
    from eval_suite.core import settings as SET  # noqa: E402
    from eval_suite.core.layout_names import batch_dir  # noqa: E402
    from eval_suite.ingest import artifacts as ART  # noqa: E402
    from eval_suite.gold import dynamic_gold as DG  # noqa: E402
    from eval_suite.gold import gold_adapter  # noqa: E402
    from eval_suite import pipeline as P  # noqa: E402
    from eval_suite.layer2 import process_contract as PC  # noqa: E402
    from eval_suite.layer2 import failure_profile as FP  # noqa: E402
    from eval_suite.layer2 import process_quality as PQ  # noqa: E402
    from eval_suite.layer2 import tool_matching as TM  # noqa: E402
    from eval_suite.gold import reference_answers as RA  # noqa: E402
    from eval_suite.gold import static_gold as SG  # noqa: E402
    from eval_suite.ingest import runlog as RL  # noqa: E402
    from eval_suite.ingest import testset as TS  # noqa: E402
    from eval_suite.scoring import scoring as S  # noqa: E402
    from eval_suite.core import usage_cost as UC  # noqa: E402
    from eval_suite.layer3 import validity as V  # noqa: E402
    from eval_suite.layer1 import judge as J  # noqa: E402
    from eval_suite.core import layers as L  # noqa: E402
    from eval_suite.layer1 import listwise as LW  # noqa: E402
    from eval_suite.layer1 import validators as VAL  # noqa: E402
    from eval_suite.report import manual_fixes as MF  # noqa: E402
    from eval_suite.report import naming as NAMING  # noqa: E402
    from eval_suite.report import task_exclusion as TASK_EXC  # noqa: E402
    from eval_suite.report import task_seq as TASK_SEQ  # noqa: E402
    from eval_suite.report import three_views as TV  # noqa: E402
    from eval_suite.report import report_three_views as RH3  # noqa: E402
    from eval_suite.layer1.judge import JudgeCache  # noqa: E402
    from eval_suite.core.llm import LLMClient  # noqa: E402
    from eval_suite.core import llm as LLM_MOD  # noqa: E402
except _ConfigError as _exc:
    print(f"✗ {_exc}", flush=True)
    raise SystemExit(2)


def _print(title: str) -> None:
    print(f"\n=== {title} ===", flush=True)
    ALOG.info("stage", title)


def _print_config() -> None:
    """启动时把本批生效的关键配置打一行出来。

    为什么值得占一行终端：配置现在是「命令行 > 环境变量 > 配置文件 > 内置默认」
    四层叠出来的，任何一层写错都会让这一批静默地跑在另一套参数上——换了评委
    模型、换了题集、封顶值还是 59。回头核对时靠记忆是不行的，所以每一条命令
    开跑前先把"这一批到底用的是什么"打在屏幕上，同时进批次日志（``09_版本与审计``
    里还有同一份的逐键版本）。
    """
    summary = config.config_summary()
    source = str(summary.get("配置文件") or "")
    source = source if source and "未使用" not in source else "内置默认"
    test_sets = [str(p) for p in (summary.get("题集（全部）") or [])]
    if len(test_sets) > 1:
        label = (f"{Path(test_sets[0]).name} 等 {len(test_sets)} 份"
                 f"（合并评测，共 {len(test_sets)} 份）")
    else:
        label = Path(str(summary.get("题集"))).name
    print(
        "配置："
        f"{source} · 题集 {label}"
        f" · 输出 {summary.get('输出根')}"
        f" · 每格最多 {summary.get('每格最多发几次')} 次"
        f" · 超时门禁 {summary.get('超时HardGate级别')}"
        f" · 评委 {'+'.join(summary.get('主评委') or []) or '未配置'}",
        flush=True,
    )
    for warning in summary.get("配置文件告警") or []:
        print(f"  ⚠ 配置：{warning}", flush=True)
    ALOG.info("config", "本批生效配置", **{k: v for k, v in summary.items()})


def _llm_event(kind: str, fields: dict) -> None:
    """把 LLM 传输层的每次尝试同时打到终端与批次日志。

    这一层存在的理由很具体：一次评委调用可以是"3 次 × 300s 超时"，中间
    没有任何别的输出，终端看上去就是死机。逐次尝试打一行，至少 5 分钟内
    一定有一次动静，而且失败原因（超时 / HTTP 码 / JSON 坏 / 截断）能当场
    看到，不用等整条记录跑完才从 error 字段里反推。
    """
    model = str(fields.get("model") or "?")
    attempt = fields.get("attempt")
    total = fields.get("max_attempts")
    elapsed = fields.get("elapsed")
    if kind == "attempt_start":
        limit = float(fields.get("timeout") or 0)
        total_limit = fields.get("total_timeout")
        if total_limit and float(total_limit) != limit:
            print(f"      · {model} 第 {attempt}/{total} 次调用"
                  f"（空闲上限 {limit:.0f}s / 总上限 {float(total_limit):.0f}s）",
                  flush=True)
        else:
            print(f"      · {model} 第 {attempt}/{total} 次调用"
                  f"（超时上限 {limit:.0f}s）", flush=True)
    elif kind == "attempt_first_chunk":
        print(f"      · {model} 首包 {elapsed}s（流式）", flush=True)
    elif kind == "attempt_ok":
        print(f"      ✓ {model} 返回 {elapsed}s · "
              f"{fields.get('total_tokens') or '—'} tokens", flush=True)
    elif kind == "attempt_fail":
        wait = fields.get("retry_after")
        tail = f"{wait}s 后重试" if wait else "不再重试"
        print(f"      ✗ {model} 第 {attempt} 次失败（{elapsed}s）："
              f"{str(fields.get('error') or '')[:140]} — {tail}", flush=True)
    ALOG.info("llm", kind, **fields)


def _resolve_layout(args) -> P.Layout:
    if args.run_dir:
        # 相对 --run-dir 必须在这里就落成**绝对路径**：下面这些路径会被原样交给
        # runner 子进程，而四个 runner 都做 ``os.path.join(base, --run-dir)``
        # （base = 脚本自己所在的目录，见 runners/*.py）。传相对路径时，原始事件流
        # 与产物被拼到 ``runners/`` 底下（``runners/eval_out/<ts>/...``），而分片
        # 工作簿（--out，按子进程 cwd 解析）留在正确位置——同一批产物一分为二，
        # 跑得通、分片也齐，只是事件流再也找不回来。
        root = Path(args.run_dir).resolve()
        if not root.exists():
            raise SystemExit(f"--run-dir 不存在：{root}")
        layout = P.Layout(root=root, batch_id=args.batch_id or root.name)
        layout.ensure()
        ALOG.configure(layout.logs)
        LLM_MOD.set_event_sink(_llm_event)
        ALOG.info("layout", "复用批次目录", root=str(layout.root),
                  batch_id=layout.batch_id, log=str(ALOG.LOG.path))
        print(f"运行日志：{ALOG.LOG.path}", flush=True)
        return layout
    # 同理（见上）：--out 也要绝对化，否则 ``layout.root`` 是相对路径，派生出的
    # --run-dir / --artifact-dir 又会被 runner 拼到它自己目录下。
    layout = P.make_layout(Path(args.out).resolve(), batch_id=args.batch_id)
    ALOG.configure(layout.logs)
    LLM_MOD.set_event_sink(_llm_event)
    ALOG.info("layout", "新建批次目录", root=str(layout.root),
              batch_id=layout.batch_id, log=str(ALOG.LOG.path))
    print(f"运行日志：{ALOG.LOG.path}", flush=True)
    return layout


def _is_test_set_workbook(path: Path) -> bool:
    """这本 xlsx 是不是一份**题集**（有「资产总览」页）。

    判据只有一条：能不能认出总览页。``<Harness>-trace.xlsx``（跑批产物）与
    ``query_testset.xlsx``（只有一张 ``query`` 页）都被它挡掉，不需要另列黑名单。
    """
    from openpyxl import load_workbook

    if path.name.endswith("-trace.xlsx"):
        return False
    try:
        workbook = load_workbook(path, read_only=True)
    except Exception:  # noqa: BLE001 - 读不开的文件不可能是题集
        return False
    try:
        return TS.resolve_sheets(workbook.sheetnames)["overview"] in workbook.sheetnames
    finally:
        workbook.close()


def _frozen_test_sets(run_dir: Path) -> list[Path]:
    """批次自己冻结着的源题集工作簿（``01_traces`` 下带「资产总览」页的那几本）。

    ``freeze_batch_inputs`` 在编译时把**每一份**源题集复制进产物目录，所以一批自带
    出处。用 ``--run-dir`` 复用批次时把它读回来，就不必把 ``--testset`` 再重敲一遍；
    而重敲错一份的代价是**静默**的：``--run-dir`` 只决定产物落在哪，题集仍按当前配置
    重新读——换了一本书，compile 会拿新书重编资产、eval 与 report 照样出分，序号与
    题号全都对得上，从产物里看不出这是另一批题。

    **顺序取自** :data:`eval_suite.pipeline.TEST_SET_MANIFEST`——合并去重是"先出现
    的那份为准"，所以顺序决定同一道题用谁的题面、权重与必有数据工具。清单缺席
    （旧批次）时退回按文件名排序，只是那个顺序未必等于当初跑的顺序。

    返回空列表 = 目录里没有可辨认的源题集（旧批次、或还没 compile）：此时维持原有
    优先级，不假装读到了什么。
    """
    traces = batch_dir(run_dir, "01_traces")
    if not traces.is_dir():
        return []
    order: list[str] = []
    manifest = traces / P.TEST_SET_MANIFEST
    if manifest.is_file():
        try:
            order = [str(name) for name in
                     (json.loads(manifest.read_text(encoding="utf-8")).get("files") or [])]
        except (OSError, ValueError):
            order = []
    candidates = [traces / name for name in order if (traces / name).is_file()]
    candidates += [path for path in sorted(traces.glob("*.xlsx"))
                   if path not in candidates]
    return [path for path in candidates if _is_test_set_workbook(path)]


def _adopt_batch_testset(args):
    """``--run-dir`` 复用批次时，让题集跟着**批次**走，而不是跟着当前配置走。

    只在调用方没有显式指定题集（``--testset`` 与 ``HARNESS_EVAL_TESTSET`` 都没有）时
    接管：批次自己冻结的那几本才是这一批真正跑过的书。显式传了就照传的走，但与批次
    冻结的不一致时**出声**——那通常意味着「想复核这一批，却换了另一本书」。
    """
    run_dir = getattr(args, "run_dir", "") or ""
    if not run_dir:
        return args
    frozen = _frozen_test_sets(Path(run_dir))
    if not frozen:
        return args
    explicit = str(getattr(args, "testset", "") or "").strip()
    from_env = os.environ.get("HARNESS_EVAL_TESTSET", "").strip()
    if not explicit and not from_env:
        args.testset = ",".join(str(path) for path in frozen)
        print(f"题集：复用批次冻结的 {len(frozen)} 份源题集"
              f"（{run_dir}／01_traces）", flush=True)
        return args
    given_paths = [piece.strip() for piece in re.split(r"[;,]", explicit) if piece.strip()]
    given = [Path(piece).name for piece in given_paths]
    # 分批跑 trace（同一批次目录连着跑几回，每回一份题集）：
    #
    #   batch --testset A,B --run-dir D          # 第一批
    #   batch --testset C,D --run-dir D          # 第二批，接着往 D 里追加
    #   all   --run-dir D --skip-batch           # 最后统一评测 + 出报告
    #
    # 关键在**题序**：题号（``seq_in_round``）必须是批次冻结全集里的位置，否则第二批
    # 的 ``q01`` 与第一批的 ``q01`` 撞名——分片互相覆盖、合并出来的轨迹张冠李戴，
    # 而产物里序号、题号、总分全都对得上，看不出任何异常。所以这里把 ``--testset``
    # 当成**追加到批次题序**，并记下本批只派发这几份的题（``stage_testsets``）。
    if explicit:
        union = list(frozen)
        seen = {path.name for path in union}
        for piece in given_paths:
            if Path(piece).name not in seen:
                union.append(Path(piece))
                seen.add(Path(piece).name)
        added = [name for name in given if name not in {p.name for p in frozen}]
        if len(union) != len(frozen):
            print(f"题集：分批跑 trace——本批新追加 {added}，批次题序扩到 "
                  f"{len(union)} 份（{[p.name for p in union]}）；"
                  f"本次只派发 {given} 的题", flush=True)
        elif sorted(given) == sorted(path.name for path in frozen):
            print(f"题集：与批次冻结的 {len(frozen)} 份源题集一致，按批次题序跑"
                  f"（{[p.name for p in frozen]}）", flush=True)
        else:
            print(f"! --testset（{given}）与批次冻结的源题集不一致："
                  f"批次里冻结的是 {[path.name for path in frozen]}；"
                  "本批只派发 --testset 那几份的题；"
                  "若只是复核这一批，去掉 --testset 即可。", flush=True)
        # 题序按累计后的全集算（路径保留原样），所以 ``config.TEST_SET_XLSX_LIST`` 要套用联合。
        args.testset = ",".join(str(path) for path in union)
        args.stage_testsets = given
    return args


def _stage_dispatch(args, questions) -> list[int] | None:
    """本批要派发的题号（1-based）；``None`` = 全部。

    分批跑 trace 时（见 :func:`_adopt_batch_testset`），题序按批次冻结的全集算，
    本批只派发 ``--testset`` 那几份题集里的题。派发子集用**题号**表示——与 runner
    的 ``--only`` 同口径，也与 ``qNN`` 分片名同一套编号，所以几批下来轨迹不会错位。

    ``Question.source_testset`` 是「这道题采用哪一份题集」的落点（同一道题在多份里
    出现时以先出现的那份为准，见 ``testset.load_questions``），按它筛。筛不中任何题
    时**直接停**：那多半是题集名写错，静默跑出一个空批次比报错难查得多。
    """
    names = getattr(args, "stage_testsets", None)
    if not names:
        return None
    wanted_names = set(names)
    wanted = sorted({int(q.seq_in_round) for q in questions
                     if getattr(q, "source_testset", "") in wanted_names})
    if not wanted:
        # 这一份题集的题**全都在**批次题序里了（同一道题在多份题集里出现时只跑一次，
        # 以先出现的那份为准，见 ``testset.load_questions``）。那不是错误：本批没有
        # 需要派发的题，轨迹沿用先出现那份的。只在**一份题都没沾上**时才算选错。
        duplicated = {name for q in questions
                      for name in (getattr(q, "duplicate_in", None) or [])}
        if wanted_names and wanted_names <= duplicated:
            print(f"题集：{sorted(wanted_names)} 的题在批次题序里**全部**是重复题"
                  f"（同一道题只跑一次，以先出现的那份为准）——本批无需派发；"
                  f"去重明细见报告第 8 页。", flush=True)
            return []
        available = sorted({getattr(q, "source_testset", "") for q in questions})
        raise SystemExit(
            f"--testset {names} 在本批题序里一道题都没命中；"
            f"批次题序里的题集是 {available}。"
        )
    return wanted


def _guard_staging(args) -> None:
    """分批派发与抽样**不能同时用**。

    抽题（``--sample`` / ``--select`` / ``--sample-random``）会把题号重排成 1..N
    （见 ``_select``），而分批派发的题号必须按批次冻结全集算。两者一起用，第二批
    的 ``q01`` 与第一批的 ``q01`` 撞名：分片互相覆盖、轨迹张冠李戴，产物里却看不出
    异常。宁可在这里停，也不静默跑出一批错位的轨迹。
    """
    if not getattr(args, "stage_testsets", None):
        return
    if (int(getattr(args, "sample", 0) or 0)
            or str(getattr(args, "select", "") or "").strip()
            or int(getattr(args, "sample_random", 0) or 0)):
        raise SystemExit(
            "分批跑 trace（--testset 追加到已冻结的批次）不能与 --sample / --select / "
            "--sample-random 同时使用：抽题会重排题号，第二批的题号会与第一批撞上。"
        )


def _select(args) -> list:
    """本批真正要跑的题：``--sample`` → ``--select`` → ``--sample-random``。

    为什么需要 ``--select``：``--sample`` 是**前缀**语义（``testset.select_sample``），
    想跑到第 8 题就得连前 7 题一起跑。定位单题排查时那是 8 倍代价，而且前 7 题的
    失败会在报告里和真正要看的那题混在一起。

    为什么需要 ``--sample-random``：冒烟一条链路时只能跑书的前几题，等于每次都拿
    同一组样本试；随机抽几题才谈得上「换一组样本也跑得通」。

    **取完子集一律重排题号**（``testset.renumber``）。这不是美化：同步模式按
    ``--only <位置>`` 一题一进程发出去，跑批脚本按位置给轨迹打序号，评测再拿轨迹
    序号回查 ``seq_in_round``。两者一旦不一致，轨迹会**静默**挂到另一道题上——报告
    照样出分、排名照样算得出来。前缀抽样天然满足这个等式，``--select`` 与随机抽样
    不满足，所以在这里统一收口。

    **题面里带 ``--only <题号>`` 是必须的**：同步模式一题一进程，进程内的题序会被
    重排成 1，而 ``--only`` 是按题序过滤的；在派发前就把题面裁剪到一条，题序与
    题号才对齐。
    """
    questions = P.prepare_questions(args.sample)
    spec = (getattr(args, "select", "") or "").strip()
    if spec:
        wanted = {int(x) for x in re.split(r"[,\s]+", spec) if x.strip().isdigit()}
        if not wanted:
            raise SystemExit(f"--select 解析不出题号：{spec!r}（示例：--select 8）")
        picked = [q for q in questions
                  if int(getattr(q, "seq_in_round", 0) or 0) in wanted]
        if not picked:
            raise SystemExit(
                f"--select {sorted(wanted)} 在 --sample {args.sample} 的范围内没有命中；"
                f"可用题号为 {[q.seq_in_round for q in questions]}")
        questions = TS.renumber(picked)
    picks = int(getattr(args, "sample_random", 0) or 0)
    if picks > 0:
        seed = getattr(args, "sample_seed", None)
        before = len(questions)
        drawn = [questions[position].seq_in_round
                 for position in TS.draw_positions(before, picks, seed)]
        questions = TS.select_random(questions, picks, seed)
        # 「抽了哪几题」必须留下可核对的痕迹。取完子集一律重排题号（见上面那段），
        # 于是**只看重排后的号永远像"又跑了前几题"**——实测 20261106 两批同 seed
        # 抽的是原始 1/11 与 1/2/11，控制台却两次都印「本批题号 [1, 2]」。把原始
        # 题号印出来并随批次冻结进 testset_manifest.json，事后才复核得了。
        args.selection = {
            "mode": "sample-random",
            "pool": before,
            "count": len(questions),
            "seed": seed,
            "drawn_seq": drawn,
            "batch_seq": [q.seq_in_round for q in questions],
            "drawn_task_ids": [q.task_id for q in questions],
        }
        print(f"随机抽题：从 {before} 题里取 {len(questions)} 题"
              f"（seed={seed if seed is not None else '未固定'}）→ "
              f"抽中原始题号 {drawn}；本批重排为 "
              f"{[q.seq_in_round for q in questions]}"
              f"（{', '.join(q.task_id for q in questions)}）", flush=True)
    else:
        args.selection = None
    return questions


def _parse_force_questions(spec: str) -> list[int]:
    """``--force-questions`` 的解析：逗号/空白分隔的 1-based 题号。

    与 ``--select`` 一样按**原始题号**（``seq_in_round``）读，但**不重排题号**——
    点名重发是在已有批次上重发几格，路径、分片、报告全部按原题号对齐；重排会把
    轨迹静默挂到另一道题上（见 :func:`_select` 的说明）。
    """
    text = (spec or "").strip()
    if not text:
        return []
    wanted: list[int] = []
    for chunk in re.split(r"[,\s]+", text):
        chunk = chunk.strip()
        if not chunk:
            continue
        if not chunk.isdigit():
            raise SystemExit(
                f"--force-questions 解析不出题号：{spec!r}（示例：--force-questions 13,25,49）")
        wanted.append(int(chunk))
    return sorted(set(wanted))


#: 已经提醒过「不在默认批次」的平台。``all`` 会把 :func:`_harnesses` 调两次
#: （评测集合一次、跑批全集一次），不记一笔同一句提示会连印两遍。
_NOTICED_OFF_DEFAULT: set[str] = set()


def _harnesses(args) -> list[str]:
    """本次要**评测**的平台。Gold 生成者永远不在其中，这是它不参评的落点。

    可选集合是 ``config.SELECTABLE_HARNESSES``（**全部已注册**的 runner），不是
    ``config.HARNESSES``（只有默认批次那几家）。差别很实在：``WorkBuddy`` 等平台
    默认 ``enabled = false``（不进默认批次），但正是最常被单点的一家
    ——``--agents WorkBuddy`` 必须能用，不能再要求先去改配置文件。
    """
    if not args.harnesses:
        targets = list(config.EVAL_AGENTS)
        unknown = [h for h in targets if h not in config.SELECTABLE_HARNESSES]
        if unknown:
            raise SystemExit(
                f"配置 [eval] agents 里有未知平台：{unknown}；"
                f"可选 {list(config.SELECTABLE_HARNESSES)}"
            )
        targets = targets or list(config.HARNESSES)
    else:
        wanted = [h.strip() for h in args.harnesses.split(",") if h.strip()]
        # Gold 生成者单独判一句。它就在 ``BATCH_RUNNERS`` 里，只按那张表校验的话，
        # ``--harnesses Claude`` 会被当成第四条赛道收下，然后它在报告里没有分数、
        # 在各层门禁里没有记录——一条静默的空跑道，比报错难查得多。
        if config.GOLD_ENABLED and config.GOLD_HARNESS in wanted:
            raise SystemExit(
                f"{config.GOLD_HARNESS} 是本批的动态 Gold 生成者，不能同时参评；"
                f"如果要把它作为被测平台，请加 --no-gold --gold-source none。"
                f"当前可选的评测平台：{list(config.HARNESSES)}"
            )
        unknown = [h for h in wanted if h not in config.SELECTABLE_HARNESSES]
        if unknown:
            raise SystemExit(f"未知平台：{unknown}；可选 {list(config.SELECTABLE_HARNESSES)}")
        off_by_default = [h for h in wanted if h not in config.HARNESSES]
        if off_by_default and not set(off_by_default) <= _NOTICED_OFF_DEFAULT:
            print(f"! 显式点名的平台不在默认批次里（[runners.<家>] enabled = false）："
                  f"{off_by_default}——本批只跑这几家 + 默认批次的其余几家由 --agents 定；"
                  f"Gold 生成者仍按 --no-gold 决定", flush=True)
            _NOTICED_OFF_DEFAULT.update(off_by_default)
        targets = wanted

    # ``--gold-harness`` 可以把一个已注册平台切成 Gold 生成者。它此时可能仍在
    # 默认的 ``HARNESSES`` / ``[eval] agents`` 里；必须摘掉，否则同一条轨迹既
    # 当被测平台又当判卷基准。
    if config.GOLD_ENABLED and config.GOLD_HARNESS in targets:
        print(f"! {config.GOLD_HARNESS} 已被指定为动态 Gold 生成者，自动从被测平台中剔除",
              flush=True)
        targets = [h for h in targets if h != config.GOLD_HARNESS]
    return targets


def _batch_harnesses(args) -> list[str]:
    """跑批要派发的全集 = 被评测的平台 + Gold 生成者。

    评测、报告与各层门禁一律只用 ``_harnesses``；这个函数只喂 ``run_batch`` 与
    ``repair_gaps``。Gold 生成者必须与三家**同题同刻**发出去：晚跑一步，它的作答
    就不再与被测答案同期，拿它当 Gold 等于用今天的行情判昨天的盘面。
    """
    targets = _harnesses(args)
    if not config.GOLD_ENABLED:
        return targets
    script = config.BATCH_RUNNERS.get(config.GOLD_HARNESS)
    if script is None or not Path(script).exists():
        print(f"! 没有 Gold 生成者脚本（{script}），本批不产出动态 Gold")
        return targets
    return [*targets, config.GOLD_HARNESS]


def cmd_selftest(args) -> int:
    ALOG.configure(Path(args.out) / "logs")
    print(f"运行日志：{ALOG.LOG.path}", flush=True)
    _print("网关自检")
    client = LLMClient()
    report = client.selftest()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    _print("题集自检")
    questions = _select(args)
    print(f"题目数：{len(questions)}")
    rounds: dict[int, int] = {}
    for question in questions:
        rounds[question.round_index] = rounds.get(question.round_index, 0) + 1
    print(f"分轮次：{dict(sorted(rounds.items()))}")
    print(f"任务类型：{_counts(q.task_type for q in questions)}")
    print(f"期望模式：{_counts(q.expected_mode for q in questions)}")
    print(f"强制Artifact：{sum(1 for q in questions if q.artifact_required)}")
    print(f"跨轮回归题：{sum(1 for q in questions if q.is_cross_round_regression)}")

    # 各层的离线自检。它们不联网、不读批次产物，因此放在这里而不是各层命令里：
    # 那些自检失败时对应命令会直接退出（如 compare 会 SystemExit），而在跑批之前
    # 跑一遍能提前发现口径被动过——那时候还没有产物可以被它搞坏。
    _print("各层口径自检")
    failures: dict[str, list[str]] = {}
    for name, check in (("config", config.selftest), ("settings", SET.selftest),
                        ("layers", L.selftest), ("scoring", S.selftest),
                        ("pipeline", P.selftest), ("judge", J.selftest),
                        ("artifacts", ART.selftest),
                        ("comparison", C.selftest), ("consistency", CS.selftest),
                        ("validity", V.selftest), ("adjudication", ADJ.selftest),
                        ("process_quality", PQ.selftest), ("process_contract", PC.selftest),
                        ("tool_matching", TM.selftest),
                       ("listwise", LW.selftest), ("runlog", RL.selftest),
                       ("testset", TS.selftest),
                        ("dynamic_gold", DG.selftest),
                        ("gold_adapter", gold_adapter.selftest),
                        ("validators", VAL.selftest),
                        ("reference_answers", RA.selftest),
                        ("static_gold", SG.selftest),
                        ("manual_fixes", MF.selftest),
                        ("naming", NAMING.selftest),
                        ("task_seq", TASK_SEQ.selftest),
                        ("task_exclusion", TASK_EXC.selftest),
                        ("three_views", TV.selftest),
                        ("usage_cost", UC.selftest),
                        ("llm", LLM_MOD.selftest),
                        ("failure_profile", FP.selftest)):
        found = check()
        if found:
            failures[name] = found
            print(f"  {name}：未通过 {len(found)} 条")
            for problem in found:
                print(f"    ⚠ {problem}")
        else:
            print(f"  {name}：OK")

    if args.json:
        report["module_selftests"] = failures
    return 0 if report.get("healthy") and not failures else 1


def _counts(values) -> dict[str, int]:
    out: dict[str, int] = {}
    for value in values:
        out[str(value)] = out.get(str(value), 0) + 1
    return out


def cmd_compile(args) -> int:
    layout = _resolve_layout(args)
    questions = _select(args)
    _print(f"编译评分资产（{len(questions)} 题）")
    P.freeze_batch_inputs(layout, questions,
                          selection=getattr(args, "selection", None))
    bundles, contract = P.compile_assets(layout, questions)
    print(f"bundle 数：{len(bundles)}")
    print(f"task_specs：{len(contract['task_specs'])}")
    print(f"输出：{layout.compile_dir}")
    if args.verbose:
        for task_id in sorted(bundles)[: args.verbose]:
            bundle = bundles[task_id]
            print(f"\n[{task_id}] {bundle.scorecard_id}")
            print(f"  ownership: {bundle.ownership}")
            print(f"  weights  : {bundle.weights}")
            print(f"  budget   : {bundle.efficiency_budget['budget']}")
            print(f"  groups   : {bundle.keyword_groups}")
            print(f"  directives: {[d.get('code') for d in bundle.directives]}")
            print(f"  sha256   : {bundle.hash()}")
    return 0


def _add_dispatch_flags(parser) -> None:
    """``--no-sync``：退回顺序派发。默认同步——见 ``pipeline._run_batch_synced``。

    做成默认开、``--no-sync`` 才关，是因为顺序派发会悄悄破坏可比性而不是悄悄失败：
    跑出来的工作簿形状完全正常、评测也照样出分，只有同一道题的三次作答隔了
    **157–207 分钟**（20261009 批次实测）这件事没地方提醒。留这条开关给「网关并发
    吃不住」的情况——同步会放大对 gildata 的瞬时请求率，撞上 ``-32000`` 限制时可以用
    它退回顺序模式重跑一批做对照（代价是那一批发回来的题就不再和市场时间无关了）。

    ``--deadline``：一题的统一截止（秒），默认 ``pipeline.SYNC_DEADLINE_SECONDS``。
    **2026-10-27 起默认 0 = 不设统一截止**（值与 ``config.TRACE_TIMEOUT_SECONDS`` 同源）。

    903 这道窗口为什么被整个撤掉：它同时误杀和漏杀。
      * 误杀——20261018 那批被 1200 秒剪掉的几格（DSH q09、Claude q08/q09）
        事件流**一直在动**，是「还在干、时间不够」；同批 Claude q07 更是跑到 2114.9 秒
        才成功交卷。
      * 漏杀——20261010 q03 那组 Codex 31 秒交卷，DSH 会话早已不出事件却仍在等，
        一个人白等到 1800.2 秒才被截止剪掉，同一道题三家的**作答窗口**差到 58 倍，
        「谁答得全」里就混进了「谁有更多时间翻资料」。
      * 代价外溢——剪掉一格会把同一题**另外几家已经跑好的结果一起作废重发**
        （``pipeline.repair_gaps`` 默认整题重发），所以每误杀一格都是成倍浪费。

    止血改由**活性**判据承担：``--idle-stall``（没动静才算失败）+
    ``--inflight-stall``（在干活就让它跑完）。想要旧口径传 ``--deadline 900``。
    非零时超过截止还会再给 ``pipeline.DEADLINE_BACKSTOP_GRACE`` 秒收尾宽限，仍不退出
    就按进程树杀掉并把那格记成未收口：一道题不该把整批堵死。

    ``--idle-stall``：事件流静默多少秒判「无进展」按现状收工（默认 60，四个 runner
    都认）。以前只有 DSH 认、值写死 300；2026-10-27 起统一到 60，依据是实测：
    带心跳的 runner 每 30 秒一条 ``tick``（历史事件流的最长事件间隔恰好 30.0 秒，
    就是心跳本身），60 秒 = 心跳连续漏两次；而真挂起过的格子静默在 1583 ~ 1800 秒
    量级，离 60 秒足够远。判据细节见 ``config.TRACE_IDLE_STALL_SECONDS``。

    ``--inflight-stall``：**一步已起步、还没走完**时的静默上限（默认 600）。这一条是
    给 claude / codex 的：它们的 stdout 只在一步走完时才落事件，生成过程不流式、
    也没有心跳，所以一次长生成/长工具的一段静默是**预期行为**——实测成功的 Claude
    运行里有过压缩静默 247.6 秒、工具调用静默 118.4 秒、纯生成静默 82.7 秒。只用 60
    秒一道闸会把它们全剪掉。详见 ``config.TRACE_INFLIGHT_STALL_SECONDS``。

    ``--dsh-approval-stall``：DSH 的提权审批挂起多少秒判「没人应答」收工（默认 90）。
    这是空转闸的**前置解释器**，不是它的替代：模型申请 ``sandbox_permissions`` 时
    ``dsh-user-approval`` 派发 ``approval/request`` waterfall 等人答复，无 UI 环境下
    没有应答者、waterfall 永久排队，事件流从 ``approval/asked`` 之后就再不产出任何
    事件——空转闸只看到「静默」，说不清是在等审批还是在等模型。20261014 批次 q04/q09
    两个平台 90 秒交卷、DSH 挂到 300 秒空转闸才被切停，输出区为空。根治不在这里：
    runner 侧的 ``--approval-mode deny`` 会让审批在派发 waterfall **之前**就被短路成
    「拒绝」，模型立刻拿到确定的反馈。这条闸是兜底与诊断。

    ``--dry-run`` 只打印派发计划不跑批。同步模式一题起三个进程、一批就是 36 个，
    投进去之前值得先看一眼命令拼对了没有。
    """
    _add_window_flags(parser)
    parser.add_argument(
        "--no-sync", action="store_true",
        help="退回顺序派发（逐平台跑完全部题）。默认按题同步派发："
             "同一题同时发给所有平台，等全组收口再进下一题")


def _add_repair_scope_flag(parser) -> None:
    """补跑的**重发范围**。默认整题重发，理由与 ``pipeline._repair_members`` 同一段。

    默认整题重发，是因为补跑要修的是「这一格没有可评的东西」，而评判是**跨平台**
    做的：只把坏的那一家补回来，它的答案比同题另两家晚了几小时，题面问的又是
    「最新价」——洞补上了，这组却不再可比。代价是那一题多跑几家，峰值并发仍等于
    一组的人数，不会多压一份内存。跑好却被重发的平台不会白跑：新结果不可用就
    自动退回原分片（见 ``pipeline.repair_gaps`` 的 ``kept_original``）。
    """
    parser.add_argument(
        "--repair-scope", choices=("group", "cell"), default="group",
        help="补跑范围：group=同题所有平台一起重发（默认，保证同题时间对齐）；"
             "cell=只补不合格的那几家（省钱，但补回来的答案会脱离同题时间线）")


def _add_window_flags(parser) -> None:
    """截止/空转/dry-run 三个与「同步与否」无关的派发参数。

    拆出来是因为 ``repair`` 也要用它们，而 ``--no-sync`` 对补跑没有意义——补跑
    永远是「同一题同时发缺的那几家」，没有顺序模式可言。
    """
    parser.add_argument(
        "--deadline", type=int, default=P.SYNC_DEADLINE_SECONDS, metavar="SECONDS",
        help=f"同题三家的统一截止秒数（默认 {P.SYNC_DEADLINE_SECONDS}）；"
             f"0=不启用，退回各 runner 自己的 --timeout")
    parser.add_argument(
        "--idle-stall", type=int, default=P.IDLE_STALL_SECONDS, metavar="SECONDS",
        help=f"四个 runner 通用：事件流静默多少秒判「无进展」收工"
             f"（默认 {P.IDLE_STALL_SECONDS}）；0=关闭。"
             "带心跳的 runner 每 30 秒一次 tick，所以 60 秒是精确阈值")
    parser.add_argument(
        "--inflight-stall", type=int, default=P.INFLIGHT_STALL_SECONDS,
        metavar="SECONDS",
        help=f"claude/codex 专用：一步已起步、还没走完时的静默上限秒数"
             f"（默认 {P.INFLIGHT_STALL_SECONDS}）；0=不限。"
             "它们的 stdout 只在一步走完时落事件，生成期静默是预期行为")
    parser.add_argument(
        "--dsh-approval-stall", type=int, default=P.APPROVAL_STALL_SECONDS,
        metavar="SECONDS",
        help=f"仅 DSH：提权审批挂起多少秒判「无人应答」收工"
             f"（默认 {P.APPROVAL_STALL_SECONDS}）；0=关闭。"
             "兜底与诊断用，根治靠 runner 的 --approval-mode deny")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="只准备题目与工作簿、打印将执行的命令，不真正跑批")


def cmd_batch(args) -> int:
    layout = _resolve_layout(args)
    _guard_staging(args)
    questions = _select(args)
    mode = "顺序" if args.no_sync else "同步（同题同时发所有平台）"
    window = ("" if args.no_sync else
              (f"，统一截止 {args.deadline}s" if args.deadline else "，无统一截止"))
    runners = _batch_harnesses(args)
    gold = [h for h in runners if config.is_gold_harness(h)]
    # 分批跑 trace：题序是本批的完整题序，但只派发 --testset 那几份的题。
    dispatch = _stage_dispatch(args, questions)
    described = (f"{len(questions)} 题" if dispatch is None else
                 f"本批派发 {len(dispatch)}/{len(questions)} 题")
    _print(f"跑批（{described} × {len(runners)} 个 runner"
           + (f"，其中 {gold[0]} 只产出动态 Gold、不参评" if gold else "")
           + f"，{mode}{window}）")
    # 题集**当场冻结**进批次目录（``cmd_all`` 同样在做）：这是分批跑 trace 的落点——
    # 第二批靠 ``01_traces/testset_manifest.json`` 才知道「这个批次已经用过哪几
    # 份题集、题序怎么排」。少了它，``--run-dir`` 复用时就认不出批次题序。
    P.freeze_batch_inputs(layout, questions,
                          selection=getattr(args, "selection", None))
    report = P.run_batch(
        layout, questions, harnesses=runners,
        timeout=args.timeout, max_followups=args.max_followups,
        synchronized=not args.no_sync, dry_run=args.dry_run,
        sync_deadline=args.deadline, idle_stall=args.idle_stall,
        inflight_stall=args.inflight_stall,
        approval_stall=args.dsh_approval_stall,
        dispatch_indices=dispatch,
    )
    for harness, entry in report["runners"].items():
        flag = "ok" if entry.get("ok") else "FAILED"
        role = "（动态 Gold，不参评）" if entry.get("role") == "gold" else ""
        print(f"  {harness:<6} {flag:<7}{role} {entry.get('error', '')}")
    if args.dry_run:
        _print_dispatch_plan(report)
    ALOG.info(
        "batch", "跑批结果汇总",
        runners={h: {"ok": bool(e.get("ok")), "role": e.get("role"),
                     "shards_found": e.get("shards_found"),
                     "shards_missing": e.get("shards_missing"),
                     "failed_questions": e.get("failed_questions") or [],
                     "failed": e.get("framework_failed_questions") or []}
                 for h, e in (report.get("runners") or {}).items()},
        trace_dir=str(layout.traces), artifacts=str(layout.artifacts),
    )
    print(f"trace 目录：{layout.traces}")
    print(f"产物目录  ：{layout.artifacts}")
    return 0 if any(e.get("ok") for e in report["runners"].values()) else 1


def _print_dispatch_plan(report: dict) -> None:
    """把 dry-run 生成的派发计划按题打出来，让同步顺序一眼能验。"""
    print(f"  派发模式：{report.get('dispatch')}")
    print(f"  统一截止：{report.get('sync_deadline_seconds') or '未启用'} 秒 / "
          f"无进展闸：{report.get('idle_stall_seconds') or '未启用'} 秒 / "
          f"在途静默上限：{report.get('inflight_stall_seconds') or '未启用'} 秒 / "
          f"DSH 审批闸：{report.get('dsh_approval_stall_seconds') or '未启用'} 秒")
    # 分批跑 trace 时 ``report["questions"]`` 会被并入**此前几批**的记录
    # （同一个批次目录连着跑几回），所以它含全部 86 题、且每题都带自己
    # 那一次的 ``dispatched_at``。要回答「**本批**派发了哪几题」只能看 ``dispatched_questions``；
    # 按 ``dispatched_at`` 过滤会把前几批的题一并印出来，读起来像这一批把整本都发了。
    info_all = report.get("questions") or {}
    planned = [qid for qid in (report.get("dispatched_questions") or [])
               if qid in info_all]
    if not planned:
        print("  本批没有派发任何题（分批模式下 --testset 那几份的题已在批次题序里）")
        return
    for qid in planned:
        info = info_all.get(qid) or {}
        at = info.get("dispatched_at")
        stamp = datetime.fromtimestamp(at).strftime("%H:%M:%S") if at else "-"
        print(f"  {qid} 派发于 {stamp}")
        for harness, entry in (report.get("runners") or {}).items():
            detail = (entry.get("questions") or {}).get(qid)
            if not detail:
                continue
            command = detail.get("command") or []
            only = command[command.index("--only") + 1] if "--only" in command else "?"
            out = command[command.index("--out") + 1] if "--out" in command else "?"
            print(f"      {harness:<6} --only {only}  ->  {Path(out).name}")


def cmd_repair(args) -> int:
    """补跑「没跑好」的格子，组内并发、组间串行，然后重新合并分片。

    为什么需要它：同步批一题同时起三个进程，机器内存见底时会打死其中一家
    （20261010 实测两格：某格 ``OpenBLAS error: Memory allocation still failed
    after 10 retries``、DSH q02 node ``Fatal process out of memory: Zone``），
    也可能一家把整题预算挂满（DSH q03 空转到 1800s 超时）。这些格子留在批次里就是洞，
    整批重跑又是四十分钟起步。

    默认**整题重发**：触发补跑的那一题，同题所有平台一起再发一遍（``--repair-scope
    cell`` 可退回只补坏的那几家）。只补坏的那一家，补回来的答案会比同题另两家晚
    几小时，而题面问的是「最新价」——洞补上了，可比性没了。整题重发时同一题仍然
    同时发，峰值并发与原始批同一个量级，不会额外压一次内存；本来跑好的平台若这
    一次没产出可用结果，自动退回原分片。

    判据只看「这一格有没有东西可评」，**先查合并后的全量 trace、再查单题分片**：顺序批
    压根没有分片，只看分片会把一整批健康的老批次读成 36 格全缺，然后把已经评过分的
    格子重跑一遍换掉。合格与否看状态是不是失败态、最终输出够不够长，不看答案好不好——
    那是评委的活。``--missing-only`` 把判据收到只认「这条记录压根不存在」。
    """
    layout = _resolve_layout(args)
    questions = _select(args)
    runners = _batch_harnesses(args)
    _print(f"补跑（检查 {len(questions)} 题 × {len(runners)} 个 runner 的单题分片；"
           "Gold 生成者的格子也要补——它缺一格，那一题的正确性就没有 Gold）")
    report = P.repair_gaps(
        layout, questions, harnesses=runners,
        timeout=args.timeout, max_followups=args.max_followups,
        sync_deadline=args.deadline, idle_stall=args.idle_stall,
        inflight_stall=args.inflight_stall,
        approval_stall=args.dsh_approval_stall,
        redo_failed=not args.missing_only, dry_run=args.dry_run,
        group_rerun=(getattr(args, "repair_scope", "group") == "group"),
        force_indices=_parse_force_questions(getattr(args, "force_questions", "")),
        force_reason=str(getattr(args, "force_reason", "") or ""),
    )
    repair = report.get("repair") or {}
    plan = repair.get("plan") or {}
    print(f"  检查 {repair.get('cells_checked')} 格，判为不合格 {repair.get('cells_bad')} 格")
    for qid in sorted(plan, key=str):
        for harness, why in sorted(plan[qid].items()):
            print(f"  {qid} {harness:<6} {why}")
    if repair.get("skipped_reason") == "max_repair_rounds":
        print(f"  已达补跑上限（{repair.get('rounds', 0)}/{config.MAX_REPAIR_ROUNDS} 轮），"
              "本次未派发。要重新开一轮，请先确认这是新的一批（换 --run-dir）")
        return 0
    if args.dry_run:
        for cell, command in sorted((repair.get("dry_run_commands") or {}).items()):
            # 从 --timeout 起截，不是「尾巴六项」：不同 runner 多出来的参数数量不同，
            # 按定长切会把 --timeout 切掉——
            # 计划里看着没设超时，发出去却有。
            tail = command[command.index("--timeout"):] if "--timeout" in command else command
            print(f"    {cell}: {' '.join(tail)}")
        print("  （--dry-run：未派发）")
        return 0
    print(f"  转好 {len(repair.get('refilled') or [])} 格 / "
          f"仍不合格 {len(repair.get('still_bad') or {})} 格")
    _print_rerun_summary(report)
    for cell, why in sorted((repair.get("still_bad") or {}).items()):
        print(f"    {cell}: {why}")
    skew = report.get("dispatch_skew") or {}
    print(f"  派发跨度（不含补跑题）：{skew.get('max_spread_seconds')} 秒；"
          f"含补跑题：{skew.get('max_spread_seconds_with_refill')} 秒")
    print(f"  下一步（编译 + 评测 + 报告）："
          f"python run_harness_eval.py all --run-dir {layout.root} --skip-batch")
    return 0 if not (repair.get("still_bad") or {}) else 1


def cmd_merge(args) -> int:
    """只把已有的单题分片重新并成 ``<Harness>-trace.xlsx``，不派发任何进程。

    为什么需要它：合并只发生在「跑批 / 补跑的收口」这一步，而收口本身也会派发进程。
    批次被打断在收口中间时（例如前四家已并好，轮到最后一家的
    时候被 Ctrl-C），有的平台 trace 已经是新题序、有的还停在上一次的旧题序，而
    ``repair`` 在「没有需要补的格子」时会**提前返回、不重新合并**（见
    ``pipeline.repair_gaps`` 的那句「不重新合并、不改写批报告」），于是没有任何
    入口能把缺的那一份补出来——只能临时写脚本去调 ``pipeline._finalize_shards``。
    这条子命令就是那个入口。

    它只读分片、只写 ``<Harness>-trace.xlsx`` 与 ``batch_report.json``：不派发、
    不补格、不改分。要补格请用 ``repair``。
    """
    if not getattr(args, "run_dir", ""):
        raise SystemExit(
            "merge 必须配 --run-dir 指向已有批次："
            "python run_harness_eval.py merge --run-dir eval_out/<批次时间戳>")
    layout = _resolve_layout(args)
    questions = _select(args)
    runners = _batch_harnesses(args)
    report_path = layout.traces / "batch_report.json"
    report: dict = {}
    if report_path.is_file():
        try:
            loaded = json.loads(report_path.read_text(encoding="utf-8"))
            report = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError) as exc:
            raise SystemExit(f"batch_report.json 读不出，合并会丢派发记录：{exc}")
    entries = report.setdefault("runners", {})
    for harness in runners:
        entry = entries.setdefault(harness, {})
        entry.setdefault("questions", {})
        for key in ("error", "shards_unreadable",
                    "framework_failed_questions", "salvaged_questions"):
            entry.pop(key, None)
    _print(f"重新合并分片（{len(questions)} 题 × {len(runners)} 家，不派发任何进程）")
    out = P._finalize_shards(layout, report, entries, runners, questions)
    for harness in runners:
        entry = (out.get("runners") or {}).get(harness) or {}
        print(f"  {harness:<15} 分片 {entry.get('shards_found')}/{len(questions)}"
              f" | 缺 {entry.get('shards_missing')}"
              f" | {Path(str(entry.get('trace_xlsx') or '')).name}"
              f"{' | ok' if entry.get('ok') else ' | !! ' + str(entry.get('error') or '')}")
    print(f"  批报告：{report_path}")
    print(f"  下一步（编译 + 评测 + 报告）："
          f"python run_harness_eval.py all --run-dir {layout.root} --skip-batch")
    return 0


def _judge_cache(args) -> JudgeCache:
    """The shared judge cache, or a disabled one under ``--mock-judge``."""
    if getattr(args, "mock_judge", False):
        return JudgeCache(None)
    path = Path(args.judge_cache) / "judge_cache.json" if args.judge_cache else None
    return JudgeCache(path, refresh=getattr(args, "refresh_judge", False))


def _apply_reference_options(args) -> None:
    """把命令行上的参考材料工作簿落到 ``config``，供 judge 包即时读取。

    默认**不覆盖**：``config.REFERENCE_GOLD_XLSX_LIST`` 留空 = 跟随本批题集工作簿
    （见 ``config.reference_gold_paths``）。四轮人阅版题集的题卡页里逐题写着应核
    事实、取数口径与量表，本来就是这批唯一被允许的资产来源，不必另指一份。
    只有显式 ``--reference-gold`` 才按给的走（逗号/分号分隔的多份）；
    ``--no-reference-gold`` 清空，表示这批评委不看任何参考材料。
    """
    if getattr(args, "no_reference_gold", False):
        config.REFERENCE_GOLD_XLSX_LIST = []
        config.REFERENCE_GOLD_XLSX = Path("")
        return
    chosen = str(getattr(args, "reference_gold", "") or "").strip()
    if not chosen:
        return  # 跟随题集：不碰 config 里那对常量
    config.REFERENCE_GOLD_XLSX_LIST = config._split_paths(chosen)
    config.REFERENCE_GOLD_XLSX = (
        config.REFERENCE_GOLD_XLSX_LIST[0] if config.REFERENCE_GOLD_XLSX_LIST else Path("")
    )


def _evaluate(args) -> tuple[P.Layout, object]:
    _apply_reference_options(args)
    layout = _resolve_layout(args)
    questions = _select(args)
    bundles, contract = P.compile_assets(layout, questions)
    print(f"已编译 {len(bundles)} 个 bundle -> {layout.compile_dir}")
    cache = _judge_cache(args)
    results = P.evaluate(
        layout, questions, bundles, contract,
        harnesses=_harnesses(args), mock_judge=args.mock_judge,
        allow_degraded_judge=args.allow_degraded_judge,
        judge_cache=cache,
        max_workers=getattr(args, "workers", 1),
        judge_workers=getattr(args, "judge_workers", 1),
        prefix=args.prefix,
        gold_source=args.gold_source,
        usd_cny=getattr(args, "usd_cny", None),
    )
    if not args.mock_judge:
        print(f"Judge 缓存：{cache.summary()}")
    return layout, results


def cmd_eval(args) -> int:
    _print("评测（校验器 + 双 Judge + 合成）")
    layout, results = _evaluate(args)
    print(f"运行数：{len(results.records)}")
    for harness, summary in results.metrics_by_harness.items():
        print(f"  {harness:<6} 成功率={summary.get('成功率')} "
              f"平均耗时={summary.get('平均耗时(秒)')}s "
              f"平均Token(父+子)={summary.get('平均总Token（父+子）')} "
              f"成本={summary.get('总成本(CNY)')}")
    for key, rows in results.perspectives.items():
        print(f"\n{key} 平台排名：")
        for row in rows:
            print(f"  {row.get('排名')}. {row.get('平台'):<6} "
                  f"{row.get('正式平均分')}  (n={row.get('可评分运行数')}, "
                  f"P0={row.get('P0数量')})")
    print(f"\n中间结果：{layout.eval_dir}")
    return 0


def cmd_admission(args) -> int:
    """Layer 3A 准入门禁：评分**之前**判定这批资产能不能拿来比。

    它刻意排在 ``eval`` 前面而不是后面：方案 §8.1 写明「检查器的 FAIL 是评测
    资产失败，不是 Agent 得零分」，所以准入不过时该做的是修资产、重编合同，
    而不是继续往下产出评分——那样只会得出一份看起来很正式、实际不可比的排名。
    本命令只依赖 ``04_runlogs`` 与 ``03_compiled_assets``，不调网关、不碰 Judge。
    """
    _print("Layer 3A 准入门禁")
    layout = _resolve_layout(args)
    missing = [
        name for name, path in (
            ("04_runlogs/runlogs.jsonl", layout.runlogs / "runlogs.jsonl"),
            ("03_compiled_assets/contract.json", layout.compile_dir / "contract.json"),
            ("03_compiled_assets/bundle_index.json", layout.compile_dir / "bundle_index.json"),
        ) if not path.exists()
    ]
    if missing:
        raise SystemExit(f"缺少准入输入：{'、'.join(missing)}；请先执行 compile 与 batch")

    ctx = A.load_context(layout.root, batch_id=layout.batch_id)
    problems = A.selftest(ctx)
    if problems:
        _print("自检未通过")
        for problem in problems:
            print(f"  ⚠ {problem}")
        return 1

    report = A.evaluate_batch(ctx)
    if args.verbose:
        print("\n逐规则：")
        by_rule: dict[str, dict[str, int]] = {}
        for check in report.checks:
            bucket = by_rule.setdefault(check.check_id, {})
            bucket[check.check_status] = bucket.get(check.check_status, 0) + 1
        for check_id in sorted(by_rule):
            print(f"  {check_id:<8} {dict(sorted(by_rule[check_id].items()))}")

    print(f"\n检查 {len(report.checks)} 条；证据裁定 {len(report.verdicts)} 条")
    print(f"证据组：{report.summary.get('evidence_groups_by_status')}")
    print(f"维度就绪：{report.summary.get('metric_readiness_counts')}")
    print(f"运行就绪：{report.summary.get('run_readiness_counts')}")
    print(f"\n批次结论：{report.batch_readiness}")
    print(f"  允许正式评分：{'是' if report.allows_formal_scoring else '否'}")
    print(f"  允许内部试跑：{'是' if report.allows_internal_trial else '否'}")
    for note in report.notes or []:
        print(f"  说明：{note}")

    # 阻断时把根因摆到台面上，否则复核者只看到一个 BLOCKED 无从下手。
    blockers = [c for c in report.checks if c.check_status == "FAIL"]
    if blockers:
        print("\n未通过的检查：")
        for check in blockers[: args.max_detail if args.max_detail else len(blockers)]:
            where = check.task_id or check.run_id or "批次"
            print(f"  {check.check_id} [{where}] {check.detail}")

    written = A.write_report(report, layout.eval_dir, prefix=args.prefix or "layer3a")
    print("\n产物：")
    print(f"  检查明细：{written['checks']}")
    print(f"  报告    ：{written['report']}")
    print(f"  矩阵    ：{written['matrix']}")
    # 非零退出码让 ``all`` 与 CI 能接住「准入没过」这件事；准入失败不是脚本错误，
    # 但也不能静默当作通过。
    return 0 if report.batch_readiness in ("READY_FULL", "READY_PARTIAL") else 1


def cmd_process(args) -> int:
    """Layer 2 过程质量：按方案 §12 对**可观测执行**打分。

    只依赖 ``03_compiled_assets`` 与 ``04_runlogs``，不调网关、不碰 Judge，
    与 ``admission`` 一样是可离线重算的确定性计算。

    当前只有 ``L2_EFFICIENCY`` 出得了分（预算已冻结）；``L2_FUNCTIONAL_PATH`` 与
    ``L2_RECOVERY`` 因 §12.1 的**过程合同尚未冻结**而返回 HOLD/UNKNOWN，
    Planning 在 §12.5 四条件不满足时不输出诊断。这不是缺陷而是如实披露，
    所以本命令**不会**生成 Layer 2 总分，只并列展示分项与可评分覆盖率（§12.6）。
    """
    _print("Layer 2 过程质量")
    layout = _resolve_layout(args)

    problems = PQ.selftest()
    if problems:
        _print("自检未通过")
        for problem in problems:
            print(f"  ⚠ {problem}")
        return 1

    # 计算与落盘都在 pipeline 里，``all`` 走的是同一个函数——两条路径不会跑出
    # 两份不一样的 Layer 2 产物（此前这里是实现，``all`` 里没有这一步）。
    summary = P.evaluate_process_quality(
        layout,
        cost_comparable=bool(args.cost_comparable),
        prefix=args.prefix or "layer2",
        out_dir=args.out_dir or None,
    )

    print(f"运行数：{summary['runs']}")
    by_status: dict[tuple[str, str], int] = {}
    for quality in summary["qualities"]:
        for dim in quality.dimensions:
            key = (dim["metric_id"], dim["status"])
            by_status[key] = by_status.get(key, 0) + 1
    print("维度状态：")
    for key in sorted(by_status):
        print(f"  {key[0]:<22} {key[1]:<8} {by_status[key]}")
    if summary["scored_efficiency"]:
        scores = [
            dim["score_0_5"]
            for quality in summary["qualities"]
            for dim in quality.dimensions
            if dim["metric_id"] == "L2_EFFICIENCY" and dim["score_0_5"] is not None
        ]
        print(f"L2_EFFICIENCY 分：n={len(scores)} "
              f"min={min(scores):.4f} max={max(scores):.4f} "
              f"均值={sum(scores) / len(scores):.4f}")
    print(f"Planning 诊断：{summary['planning_status']}（非维度，§12.5）")
    print(f"Layer 2 总分：{summary['totals']} 条（§12.6 条件不齐时不生成，为 0 属预期）")
    for note in summary["notes"]:
        print(f"  说明：{note}")

    # 「为什么功能路径/失败恢复不出分」要能答到项、答到题。合同把 §12.1 的九项
    # 逐题冻结状态写成文件；这里把它和 Trace 字段覆盖率一起打出来，否则读者只能
    # 拿到一句「过程合同未冻结」，无法判断是缺资产、缺采集还是缺实现。
    contract = summary.get("process_contract") or {}
    print()
    if contract:
        for line in PC.console_lines(contract):
            print(line)
    else:
        print("过程合同：未编译（03_compiled_assets/process_contract.json 缺失），T/P/V/R 记 UNKNOWN")

    audit = summary.get("trace_field_audit") or {}
    if audit:
        print(f"Trace 采集覆盖率（Layer 2 方案第五节，{audit['runs']} 条 runlog）：")
        for priority, rate in sorted((audit.get("coverage_by_priority") or {}).items()):
            print(f"  {priority}：{rate * 100:.1f}%")
        blocked = audit.get("blocked_dimensions") or {}
        if blocked:
            # Planning 不是维度（§12.5），它不在 ``layers.DIMENSION_CN`` 里，
            # 直接查会打出裸 id ``L2_PLANNING``。
            labels = {"L2_PLANNING": "规划诊断（非维度）"}
            print("  缺字段挡住的维度：" + "、".join(
                f"{labels.get(dim) or L.DIMENSION_CN.get(dim, dim)} {n} 条"
                for dim, n in sorted(blocked.items())
            ))
        missing = audit.get("missing_fields") or []
        if missing:
            print(f"  至少一条没采到的字段（{len(missing)} 个）：{'、'.join(missing)}")

    print("\n产物：")
    print(f"  {summary['path']}")
    print(f"  权重来源：{PQ.WEIGHTS_PROVENANCE}")
    # 维度没算全是常态而非异常，因此这里**不**用非零退出码；真正的门在 admission。
    return 0


def cmd_report(args) -> int:
    _print("生成报告")
    layout = _resolve_layout(args)
    payload = _artifact_path(layout.eval_dir, "eval_results.json", args.prefix)
    if not payload.is_file():
        raise SystemExit(f"缺少评测中间结果：{payload}；请先执行 eval")
    exclusion = TASK_EXC.Exclusion.from_spec(getattr(args, "exclude_tasks", ""))
    results = _load_results(layout, prefix=args.prefix, exclusion=exclusion)
    if exclusion:
        # 剔除必须出声：静默少算几道题，读者只会以为报告本来就这些题。
        print(f"  {TASK_EXC.describe(exclusion, results)}")
    written = P.write_reports(results, layout, prefix=args.prefix,
                              exclude_tasks=exclusion.tasks)
    for path in written["workbooks"]:
        print(f"  工作簿：{path}")
    print(f"  HTML  ：{written['html']}")
    if written.get("three_view_html"):
        print(f"  三视角：{written['three_view_html']}")
    return 0


def cmd_manual_report(args) -> int:
    """回读人工修改后的 06/07 工作簿，重算并写一份独立报告。

    原 ``eval_results.json`` 与自动版报告都不动；人工修订只作用于本次内存中的
    ``EvalResults``。默认输出 ``06_reports/Agent_Harness_Eval_<题集>_manual_review_<批次>_main_report.html``，需要
    Excel 时再加 ``--workbooks``。
    """
    _print("生成人工修正版报告")
    layout = _resolve_layout(args)
    paths: list[Path] = []
    perspective_map: dict[str, str] = {}
    for name, perspective in (("perspective_one", "P1"), ("perspective_two", "P2")):
        raw = getattr(args, name, "") or ""
        if raw:
            path = Path(raw)
            paths.append(path)
            perspective_map[str(path.resolve())] = perspective
    for raw in getattr(args, "manual_fix", None) or []:
        if raw:
            paths.append(Path(raw))
    if not paths:
        paths = MF.discover(layout.reports)
    if not paths:
        raise SystemExit(
            "没有找到人工修正表；请用 --manual-fix 指定（文件名没有标记也行，"
            "只给一份即按审阅一处理），或用 --perspective-one / --perspective-two "
            "指定两份 xlsx，或把带“审阅一/P1、审阅二/P2”"
            "（历史名“视角一/P1、视角二/P2”同样识别）的文件放到 06_reports 下"
        )
    if len({str(p.resolve()) for p in paths}) != len(paths):
        raise SystemExit("同一份人工修正表被重复指定，请检查命令")

    bundle = MF.load(
        paths,
        perspective_map=perspective_map,
        adopt_reviewed=bool(getattr(args, "adopt_reviewed", False)),
    )
    exclusion = TASK_EXC.Exclusion.from_spec(getattr(args, "exclude_tasks", ""))
    results = _load_results(layout, prefix=args.prefix, exclusion=exclusion)
    if exclusion:
        print(f"  {TASK_EXC.describe(exclusion, results)}")
    # Layer 3 的自动检查器产物早于人工定稿；23/21/22 页已经把准入、门禁与
    # 检查族结论逐条改写。HTML 若继续读旧 JSON，会和定稿 Excel 直接矛盾
    # （例如自动 BLOCKED/INVALID vs 定稿 PARTIAL_MANUAL/HOLD）。
    manual_layer3: dict[str, list[list[str]]] = {}
    try:
        import openpyxl

        book = openpyxl.load_workbook(paths[0], data_only=True, read_only=True)
        for key, sheet in (
            ("23", "23_Layer3发布门禁"),
            ("21", "21_Layer3B检查族"),
            ("22", "22_Layer3B逐项检查"),
        ):
            if sheet in book.sheetnames:
                rows = [
                    ["" if value is None else str(value) for value in row]
                    for row in book[sheet].iter_rows(values_only=True)
                ]
                if key == "23":
                    # 23 页每一行都重复同一段审计指针；在表里逐行展示只是噪声，
                    # 收成表尾一条脚注，信息不丢。
                    cleaned = []
                    for row in rows:
                        cells = []
                        for cell in row:
                            match = re.search(r"\s*(18次专项步骤11分对象门禁：.*)$", cell)
                            if match:
                                manual_layer3.setdefault("23note", [match.group(1)])
                                cell = cell[: match.start()]
                            cells.append(cell.rstrip())
                        cleaned.append(cells)
                    rows = cleaned
                manual_layer3[key] = rows
        book.close()
    except Exception as exc:  # noqa: BLE001
        print(f"  ⚠ 未能回读 Layer 3 人工定稿页：{exc}")
    if manual_layer3:
        results.diagnostics["人工定稿Layer3"] = manual_layer3
    summary = MF.apply_to_results(
        results,
        bundle,
        include_efficiency=("P2",) if args.p2_include_efficiency else (),
    )
    if getattr(args, "adopt_reviewed", False):
        # 单表报告（只给一份人工修正表）时，这份表同时供 P1/P2 使用：维度分照抄，
        # 另一套视角按自己的口径重算；两份表都在时才各用各的。
        adopted = MF.adopt_reviewed(
            results, bundle, source=next(iter(bundle.reviewed)) if len(bundle.reviewed) == 1 else None
        )
        for perspective, count in adopted.items():
            print(f"  {MF.PERSPECTIVE_CN.get(perspective, perspective)}："
                  f"采纳工作簿定稿分 {count} 条运行")
        MF.refresh_summary(results, summary)

    # manual-report 走的是冻结结果回读路径，不会经过 write_reports；这里必须
    # 显式挂回 Layer 1B 与各层门禁，否则人工修正版会把“未挂载”误显示成
    # “本批未产出”，相对比较和过程质量页签会整页空白。
    P.attach_layer_status(
        results, layout, prefix=(args.prefix or '').strip('-'),
        exclude_tasks=exclusion.tasks, write_summary=False,
    )

    from eval_suite.report.report_html import write_html

    if getattr(args, "p1p2_tasks", ""):
        from eval_suite.report import three_views as TV

        TV.COMMON_TASK_SCOPE = frozenset(
            piece.strip()
            for piece in re.split(r"[,\s，、]+", args.p1p2_tasks)
            if piece.strip()
        )
        # 主报告（总览 / 平台对比 / 方法页）读的是 results.perspectives；
        # 三视角页按 COMMON_TASK_SCOPE 只统计共同题，且逐题分原样采纳 03 的
        # 「正式最终分」。两边必须同源：只按维度重算会与定稿分差 0.7 分左右，
        # 同一份 HTML 就出现「审阅一 84.92」与「P1 84.21」两套同名分数。
        model = TV.build_model(results, MF.load([]))
        scope_records = [
            record for record in results.records
            if record.task_id in TV.COMMON_TASK_SCOPE
        ]

        def _mean(values):
            numbers = [value for value in values if value is not None]
            return round(sum(numbers) / len(numbers), 2) if numbers else None

        for view in ("P1", "P2"):
            rows = ((model.get("views") or {}).get(view) or {}).get("rows") or []
            summary_rows = []
            for row in rows:
                harness = str(row.get("harness") or "")
                group = [record for record in scope_records if record.harness == harness]
                scores = [record.scores[view] for record in group if view in record.scores]
                weights = [
                    getattr(score, "available_weight", None) for score in scores
                ]
                summary_rows.append({
                    "平台": harness,
                    "运行数": len(group),
                    "可评分运行数": sum(
                        1 for score in scores if getattr(score, "official_score", None) is not None
                    ),
                    "正式平均分": row.get("final"),
                    "原始平均分": row.get("raw_mean"),
                    "Direct平均分": _mean([
                        getattr(score, "official_score", None)
                        for score in scores if getattr(score, "mode", "") == "Direct"
                    ]),
                    "Dynamic平均分": _mean([
                        getattr(score, "official_score", None)
                        for score in scores if getattr(score, "mode", "") == "Dynamic"
                    ]),
                    "P0数量": sum(
                        1 for score in scores if getattr(score, "hardgate_level", "") == "P0"
                    ),
                    "P1候选数": sum(
                        1 for score in scores if getattr(score, "hardgate_level", "") == "P1"
                    ),
                    "汇总分母": len(group),
                    "剔除运行数": 0,
                    "剔除题": [],
                    "平均有效权重": _mean(weights),
                    "归一化策略": "按实际可评分权重归一",
                    "排名": row.get("rank"),
                })
            results.perspectives[view] = summary_rows
        # 顶部「人工修正」横幅的定稿后排名与正文同源；不刷新就会停在
        # 只回放 06/07、未收窄题集的那一版分数。
        MF.refresh_summary(results, results.diagnostics.get("人工修正") or {})

    label = MF.report_label(paths)
    output = Path(args.output) if args.output else layout.reports / NAMING.report_name(
        label, results.batch_id, NAMING.KIND_MAIN, ".html")
    html_path = write_html(results, output)

    workbooks: list[Path] = []
    if args.workbooks:
        from eval_suite.report.report_excel import write_workbooks

        workbooks = write_workbooks(results, layout.reports, prefix=label)

    stats = summary.get("统计") or {}
    for perspective in ("P1", "P2"):
        row = stats.get(perspective)
        if not row:
            continue
        print(
            f"  {row['视角']}：06 应用 {row['06已应用维度数']} 条"
            f"（改变 {row['06分数改变数']} 条），"
            f"07 应用 {row['07已应用数']} 条"
            f"（确认 P0/{row['07确认P0']}、P1/{row['07确认P1']}，"
            f"驳回 {row['07驳回数']}，证据不足 {row['07证据不足数']}）"
        )
    for warning in bundle.warnings:
        print(f"  ⚠ {warning}")
    print(f"  HTML：{html_path}")
    for path in workbooks:
        print(f"  工作簿：{path}")
    return 0


def cmd_tri_report(args) -> int:
    """Generate the P0/P1/P2 report from the two reviewed workbooks.

    P0/P1 intentionally read the full-dimension review grid (old perspective
    one); P2 reads the non-efficiency review grid (old perspective two).  This
    keeps each reviewer's HardGate decisions attached to the score grid they
    actually reviewed instead of manufacturing a single "merged" decision.
    """
    _print("生成三视角评测报告")
    layout = _resolve_layout(args)
    paths: list[Path] = []
    perspective_map: dict[str, str] = {}
    for name, perspective in (("perspective_one", "P1"), ("perspective_two", "P2")):
        raw = getattr(args, name, "") or ""
        if raw:
            path = Path(raw)
            paths.append(path)
            perspective_map[str(path.resolve())] = perspective
    for raw in getattr(args, "manual_fix", None) or []:
        if raw:
            paths.append(Path(raw))
    if not paths:
        paths = MF.discover(layout.reports)
    if not paths:
        raise SystemExit(
            "没有找到人工修正表；请用 --manual-fix 指定（文件名没有标记也行，"
            "只给一份即按审阅一处理），或用 --perspective-one / --perspective-two "
            "指定两份 xlsx，或把带“审阅一/P1、审阅二/P2”"
            "（历史名“视角一/P1、视角二/P2”同样识别）的文件放到 06_reports 下"
        )
    if len({str(p.resolve()) for p in paths}) != len(paths):
        raise SystemExit("同一份人工修正表被重复指定，请检查命令")

    bundle = MF.load(paths, perspective_map=perspective_map)
    results = _load_results(layout, prefix=args.prefix)
    MF.apply_to_results(results, bundle)
    model = TV.build_model(
        results,
        bundle,
        tfp_lambda=args.tfp_lambda,
        tfp_cap=args.tfp_cap,
        p2_source=args.p2_source,
    )

    label = MF.report_label(paths)
    output = Path(args.output) if args.output else layout.root / NAMING.report_name(
        label, results.batch_id, NAMING.KIND_THREE_VIEWS, ".html")
    html_path = RH3.write_html(model, output)

    for view in TV.VIEWS:
        print(f"  {view}：")
        for row in model["views"][view]["rows"]:
            print(
                f"    {row['harness']:<6} raw={row['raw_mean'] if row['raw_mean'] is not None else '—'} "
                f"hardgate={row['hardgate_mean'] if row['hardgate_mean'] is not None else '—'} "
                f"F={row['tfp_failures']} D={row['tfp_deduction']} "
                f"final={row['final'] if row['final'] is not None else '—'} "
                f"rank={row['rank'] if row['rank'] is not None else '—'}"
            )
    if bundle.warnings:
        for warning in bundle.warnings:
            print(f"  ⚠ {warning}")
    print(f"  共同可评题：{len(model.get('common_tasks') or [])}/{model.get('planned_tasks')}")
    print(f"  HTML：{html_path}")
    return 0


def _artifact_path(directory, name: str, prefix: str = "") -> Path:
    """同名产物取哪一份：**本次前缀优先，固定名兜底**。

    旁路验证（``--prefix _MOCK``）和正式批次可以共用同一个 ``05_evaluation``，
    所以同一类产物会同时存在两份。规则只此一条、全流程共用——每个读取点各判一次
    的后果不是报错，而是报告的某个角落描述着另一批次的数据。
    """
    if prefix:
        prefixed = Path(directory) / f"{prefix}_{name}"
        if prefixed.is_file():
            return prefixed
    return Path(directory) / name


def _consistency(args, *, layout=None, prefix: str = ""):
    """Layer 1C 主体，供 ``consistency`` 与 ``all`` 共用。返回 payload（或 None）。

    读两样东西：Layer 1B 的比较产物，和 Layer 1A 的绝对分。**顺序有实质含义**
    （§11.2 第 1 步）：先确认首轮相对比较已封存，再看绝对分。未封存时
    ``consistency.evaluate_batch`` 会在读绝对分之前直接返回 ``not_verifiable``，
    这里的代码结构要与之一致——不然"顺序"就只剩注释在守。

    缺 Layer 1B 产物**不报错、不中断**：那一层的缺席是一种已知状态，本层整层
    记 ``not_verifiable``，与 Layer 3B 缺产物记 HOLD 是同一个口径。
    """
    if layout is None:
        layout = _resolve_layout(args)

    comparison = None
    # 「同名产物：本次前缀优先，固定名兜底」。旁路验证（``--prefix _MOCK``）跑在正式
    # 批次目录里，此时两种产物并存，本层要核对的是**本次**算出的那一份；只认固定名
    # 会让 X 批次的复核结论描述 Y 批次的数据。找不到就退回固定名。
    comparison_path = _artifact_path(layout.eval_dir, C.REPORT_NAME, prefix)
    if comparison_path.exists():
        comparison = json.loads(comparison_path.read_text("utf-8"))
    else:
        print(f"  ⚠ 缺 {comparison_path.name}，本层无法执行（须先跑 compare）")

    records: list = []
    results_path = _artifact_path(layout.eval_dir, "eval_results.json", prefix)
    if results_path.exists():
        results = json.loads(results_path.read_text("utf-8"))
        records = results.get("records") or []
    elif comparison is not None:
        # 只在真的要读绝对分时才提示缺它。没有比较产物时本层本来就不读绝对分，
        # 此时报"缺绝对分"会指向一个无关的方向。
        print(f"  ⚠ 缺 {results_path.name}，无法核对绝对分")

    payload = CS.evaluate_batch(comparison, records)
    CS.write_report(payload, layout.eval_dir, prefix=prefix)
    return payload


def cmd_consistency(args) -> int:
    """Layer 1C 评分一致性复核（方案 §11）。

    拿"谁更好"（Layer 1B）去照"打了几分"（Layer 1A），看绝对分有没有用统一尺度。
    六种异常：排序反向、分值拉开异常、区分度不足、事实冲突、量尺漂移、不可核验；
    四种结论：合理、需复核、建议修正、不可核验。

    **它发现异常，但不改分。** §11 开头就把定位写死了：这是发现异常的机制，不是
    用排名改分的捷径。名次和分数是两把尺子，拿前者去覆盖后者等于把相对比较偷偷
    变成绝对分。任何修分要走新 Score Bundle 版本并保留原分与修订原因。

    前置是 ``compare``：它必须**先**跑完且首轮未被锚定物污染。先看绝对分再比较，
    相对结论里就混进了锚定效应，而产物上看不出来。

    本层阈值方案正文未给（§11.1 原文用「明显」这种未定义词），当前用的是可执行的
    缺省值，产物里显式标了 ``approved: false``。
    """
    _print("Layer 1C 评分一致性复核")
    payload = _consistency(args, prefix=args.prefix)
    if payload is None:
        return 1

    if not payload["layer1b_sealed"]:
        print(f"  首轮未封存：{payload['seal_reason']}")
        print("  本层不读取绝对分、不产出复核结论")
        print("\n产物：")
        name = f"{args.prefix}_{CS.REPORT_NAME}" if args.prefix else CS.REPORT_NAME
        print(f"  {Path(_resolve_layout(args).eval_dir, name)}")
        return 0

    summary = payload["summary"]
    counts = summary["verdict_counts"]
    print(f"  相对关系 {summary['relative_claims']} 条"
          f"，并列组 {summary['confidence_claims']} 个"
          f"，可核对绝对分 {summary['runs_with_absolute']} 条")
    print(f"  复核结论：" + "、".join(f"{k}={v}" for k, v in sorted(counts.items())))

    anomalies = summary["anomaly_counts"]
    if anomalies:
        print(f"  异常："
              + "、".join(f"{k}={v}" for k, v in sorted(anomalies.items())))
        print(f"  （指向具体问题的 {summary['actionable']} 条，"
              f"观察项/不可判定 {summary['observations']} 条）")

    for verdict in payload["verdicts"][:8]:
        where = verdict["comparison_id"] or "(本批)"
        print(f"    {verdict['outcome']:<19} {where:<16} "
              f"{verdict['dimension'] or '-':<18} {verdict['business']}")
    if len(payload["verdicts"]) > 8:
        print(f"    ……另有 {len(payload['verdicts']) - 8} 条见产物")

    not_run = sorted(k for k, v in payload["coverage"]["checks"].items()
                     if v == "NOT_RUN")
    if not_run:
        print(f"  未执行的检查：{'、'.join(not_run)}"
              f"（理由见产物 coverage.not_run_reason）")
    # 闸门挡下的和被跳过的不一样：前者有可比对象、是判据主动不收，后者根本没有
    # 可执行条件。合成一句印出来会让人以为"judge_produced_gate 没跑"，而它跑了，
    # 还拦下了东西——那个"拦下多少"才是这一行真正的信息。
    gate = payload["coverage"].get("judge_produced_gate") or {}
    if gate.get("skipped"):
        print(f"  判据闸门：{gate['skipped']} 个维度未核"
              f"（相对关系只能核由 Judge 打出的维度；"
              f"未被核对 ≠ 核对通过，明细见 coverage.judge_produced_gate）")
    if not payload["thresholds"]["approved"]:
        print(f"  ⚠ 阈值未审批：material_gap={payload['thresholds']['material_gap']:g}"
              f"、close_gap={payload['thresholds']['close_gap']:g}"
              f"（方案 §11.1 未给定量阈值，须在正式批次前校准冻结）")

    print("\n  * 本层只发现异常，不修改任何分数（§11）；修分须走新 Score Bundle 版本")

    print("\n产物：")
    name = f"{args.prefix}_{CS.REPORT_NAME}" if args.prefix else CS.REPORT_NAME
    print(f"  {Path(_resolve_layout(args).eval_dir, name)}")
    return 0


def cmd_adjudicate(args) -> int:
    """人工审定记录（方案 §15）。

    这一步做**记账**：从评测中间结果里列出待裁决的 HardGate 候选与待复核维度，
    写进 ``adjudications.json``（与 ``validity`` 读的是同一个文件）。它**不改任何
    分数**，也不自动给出裁决结论——``pending`` 就是 ``pending``，需要人填。

    §15 的另一半「资产规则变化时评估全部受影响候选」在这里只算**范围**
    （``affected_scope``），实际重算走新 Score Bundle 版本，由 ``pipeline`` 执行并
    保留原分与修订原因。

    为什么"生成待裁决清单"也要单独一条命令：``B-HG-003`` 判的是"有没有裁决留痕"，
    而留痕只能由人造出来。把生成清单这一步自动化，至少能保证进池的项不漏、已裁决
    的项不重复进池——这两件事手工做必然出错，且出错时不报错。
    """
    _print("人工审定记录")
    layout = _resolve_layout(args)
    eval_dir = layout.eval_dir

    results_path = eval_dir / "eval_results.json"
    if not results_path.exists():
        print(f"  ⚠ 缺 {results_path.name}；请先执行 eval")
        return 1
    records = (json.loads(results_path.read_text("utf-8")).get("records")) or []

    path = eval_dir / ADJ.FILE_NAME
    existing = ADJ.load(path)
    if existing and not args.overwrite:
        print(f"  已存在 {len(existing)} 条裁决记录；未改动（--overwrite 可重建待裁决清单）")
        print(f"  {path}")
        return 0

    # 出池判据与 validity / pipeline 同口径：按 (运行, label)，不按 label。同一
    # label 出现在多条运行上时，按 label 筛会让一条运行的裁决把另一条运行的同名
    # 候选也吞掉。
    pending = ADJ.pending_from_results(records, existing)

    # 裁决记录必须自带"我是看哪个版本时做的判断"。写 task_id 进去等于把这个字段
    # 变成装饰——资产一更新，旧裁决就再也分不清是针对旧合同还是新合同，而两种情形
    # 的处置完全不同。取批次所有输入产物的字节摘要：任一份变了，哈希就变。
    input_hash = ADJ.input_digest(eval_dir)
    if not input_hash:
        print("  ⚠ 取不到批次输入产物的摘要；input_hash 将为空，"
              "资产更新后无法判断旧裁决是否仍适用")

    draft = [
        ADJ.Adjudication(
            review_id=f"RV-{index:04d}",
            issue_type=item["issue_type"],
            contract_clause=item["contract_clause"],
            original_finding=item["original_finding"],
            evidence=item["evidence"],
            # 处置与结论留空是**有意的**：这两个字段是人的判断，填默认值等于把
            # 未裁决伪装成已裁决，而 B-HG-003 恰好只看有没有留痕。
            action="accept_original",
            decision="unresolved",
            reason="",
            reviewer="",
            input_hash=input_hash,
            affected_scope={"run_id": item.get("run_id", ""),
                            "task_id": item.get("task_id", ""),
                            "harness": item.get("harness", "")},
        )
        for index, item in enumerate(pending, start=1)
    ]
    ADJ.save(draft, path)

    by_type: dict[str, int] = {}
    for item in pending:
        by_type[item["issue_type"]] = by_type.get(item["issue_type"], 0) + 1
    print(f"  待裁决 {len(pending)} 条：" + "、".join(
        f"{k}={v}" for k, v in sorted(by_type.items())))
    if existing:
        # 数的是"定位到运行的记录数"，不是记录条数：缺 affected_scope.run_id 的
        # 记录一条都挡不住候选进池（见 ADJ.recorded_keys），把它算进去会让人以为
        # 出池了、实际没有。
        print(f"  （已有 {len(existing)} 条裁决记录，其中 "
              f"{len(ADJ.recorded_keys(existing))} 条定位到了运行、不再进池）")
    print("  当前全部为 unresolved：需人工填写 action / decision / reason / reviewer")
    print("\n产物：")
    print(f"  {path}")
    print("\n下一步：裁决后重跑 validity，让 hardgate_decided 与 reviews_closed 成立")
    return 0


def cmd_validity(args) -> int:
    """Layer 3B 可信性检查 + 发布门禁（方案 §14、§16）。

    做的是**评分后**的复核：分是不是按冻结合同算出来的、缺失有没有被
    静默转成 0、HardGate 有没有在裁决前生效、跨平台分母一致不一致。
    它**不重新评价答案质量**，也不改任何普通分——那是 Layer 1 的事。

    与 ``admission`` 的关系：准入看素材能不能评（Layer 3A），本命令看
    评出来的东西可不可信（Layer 3B）。两者都不产出维度分。

    缺产物一律记 ``HOLD`` 而不是 ``VALID``；把「没检查」写成「检查通过」
    会让人以为这一环已经过审。
    """
    _print("Layer 3B 可信性检查")
    layout = _resolve_layout(args)
    ctx = V.load_context(layout.root, batch_id=layout.batch_id)
    if ctx.missing:
        for path in ctx.missing:
            print(f"  ⚠ 缺产物：{path}")

    problems = V.selftest()
    if problems:
        print("  自检未通过：")
        for problem in problems:
            print(f"    ⚠ {problem}")
        return 1

    report = V.evaluate_batch(ctx)
    written = V.write_report(report, layout.eval_dir, prefix=args.prefix or "layer3b")

    counts = report.summary["checks_by_status"]
    print(f"  检查 {report.summary['checks_total']} 项："
          + "、".join(f"{k}={v}" for k, v in sorted(counts.items())))
    print("  检查族结论：")
    for family_id, verdict in report.families.items():
        mark = "*" if verdict.critical_for_release else " "
        print(f"   {mark} {family_id:<14} {verdict.name_cn:<8} {verdict.status:<8} {verdict.detail}")
    print("  （* 为发布关键族）")

    release = report.release
    print(f"\n  发布门禁：{release['status']}")
    for condition in release["conditions"]:
        print(f"    [{'✓' if condition['ok'] else '✗'}] {condition['label']}"
              f" —— {condition['evidence']}")
    if release["degrade_note"]:
        print(f"  降级口径：{release['degrade_note']}")

    failing = [c for c in report.checks if c.status != "VALID"]
    if failing:
        print(f"\n  未通过项 {len(failing)} 条，前 12 条：")
        for check in failing[:12]:
            print(f"    [{check.status:<7}] {check.check_id} {check.observed}")
            if check.remediation:
                print(f"              处置：{check.remediation}")

    print("\n产物：")
    print(f"  {written['json']}")
    print(f"  {written['csv']}")
    # 与 admission 同口径：可信性不过不中断链路，退出码留给调用方判断。
    return 0


def _compare(args, *, layout=None, questions=None, bundles=None, contract=None):
    """Layer 1B 主体，供 ``compare`` 与 ``all`` 共用。

    返回 ``(payload, case_count)``；无可比较组时返回 ``(None, 0)``——比较缺席是
    一种**已知状态**（候选不足），不是错误：``validity`` 会把它记成 HOLD 并给出
    "执行 Layer 1B 后重跑"的处置，比在这里中断链路更符合 §14 的记法。
    """
    _apply_reference_options(args)
    if layout is None:
        layout = _resolve_layout(args)
    runlogs_path = layout.runlogs / "runlogs.jsonl"
    if not runlogs_path.exists():
        print(f"  ⚠ 缺输入：{runlogs_path}；请先执行 compile 与 batch")
        return None, 0
    runlogs = [json.loads(line) for line in
               runlogs_path.read_text("utf-8").splitlines() if line.strip()]

    # 单独跑 compare 时，绝对分那条链路没有先执行，``gold_adapter`` 里没有本批
    # 动态 Gold；Judge 包会把它作为参考材料，所以这里从落盘产物补一次。
    dynamic_records = DG.load(layout.root)
    if dynamic_records:
        gold_adapter.set_dynamic_gold(
            dynamic_records,
            prefer=(getattr(args, "gold_source", "none") == "dynamic"),
            enabled=(getattr(args, "gold_source", "none") != "none"),
        )

    if questions is None:
        questions = _select(args)
    question_map = {q.task_id: q for q in questions}
    if bundles is None or contract is None:
        bundles, contract = P.compile_assets(layout, questions)

    cases = C.build_cases(runlogs, question_map, bundles, contract)
    if not cases:
        print("  ⚠ 没有可比较的组（每题的合格候选不足 2 份）")
        return None, 0
    total = sum(len(case.identity) for case in cases)
    print(f"  比较组 {len(cases)} 个，候选共 {total} 份"
          f"（每组 {len(cases[0].identity)} 份）")

    problems = C.selftest()
    if problems:
        print("  自检未通过：")
        for problem in problems:
            print(f"    ⚠ {problem}")
        return None, 0

    bindings = []
    if args.mock_judge:
        run = _mock_comparison_run(cases)
        bindings_note = "占位 Judge（结果不可发布）"
    else:
        client = LLMClient()
        bindings = J.resolve_comparison_bindings(client, probe=True)
        _assert_compare_judges(bindings, runlogs, allow_degraded=args.allow_degraded_judge)
        cache = C.ComparisonCache(
            (Path(args.judge_cache) / "comparison_cache.json") if args.judge_cache else None,
            refresh=args.refresh_judge,
        )
        run = _live_comparison_run(client, bindings, cache)
        bindings_note = "、".join(f"{b.judge_id}={b.resolved}" for b in bindings)

    payload = C.evaluate_batch(cases, run)
    payload["judge_bindings"] = [
        {
            "judge_id": getattr(b, "judge_id", ""),
            "family": getattr(b, "family", ""),
            "resolved": getattr(b, "resolved", ""),
        }
        for b in bindings
    ]
    payload["judge_mode"] = bindings_note
    # 评委人数显式落盘：报告要靠它决定"是否提示本批为单评委"。占位 Judge 的
    # ``bindings`` 是空列表，若不显式写，报告会把 mock 批次当成"0 位评委"，
    # 提示语静默消失——而 mock 正是用来先看报告长什么样的。
    payload["judge_count"] = len(bindings) or (1 if args.mock_judge else 0)
    C.write_report(payload, layout.eval_dir, prefix=args.prefix)
    ALOG.info(
        "compare", "Layer 1B 完成", groups=len(cases),
        candidates=total, judge_mode=bindings_note,
        invalid_judges=(payload.get("summary") or {}).get("invalid_judges") or [],
        report=str(layout.eval_dir / (f"{args.prefix}_{C.REPORT_NAME}"
                                     if args.prefix else C.REPORT_NAME)),
    )
    return payload, len(cases)


def cmd_compare(args) -> int:
    """Layer 1B 多答案匿名单盲比较（方案 §10）。

    同题多份交付**互相比较**，产出相对关系与可接受性：谁更符合要求、差在哪个
    维度、有没有达到最低交付线。它不产绝对分、不加权重、不用多数答案顶替 Gold，
    也不把过程与成本混进用户结果排序。

    **首轮严格排除锚定物**（绝对分、原评分理由、平台排名、其他评委结论、
    Layer 2 分）。首轮一旦被锚定，后面所有"相对结论"都只是绝对分的复述，
    Layer 1C 也就失去参照物——那才是这套双视角设计真正的损失。

    只读 ``03_compiled_assets`` 与 ``04_runlogs``，产物落
    ``05_evaluation/layer1b_comparison.json``（``validity`` 按固定名读它）。
    """
    _print("Layer 1B 多答案匿名单盲比较")
    payload, count = _compare(args)
    if payload is None:
        return 1
    del count  # 组数已在 _compare 内打印

    summary = payload["summary"]
    counts = "、".join(f"{k}={v}" for k, v in sorted(summary["alignment_counts"].items()))
    print(f"  对齐结论：{counts or '无'}")
    if summary["invalid_judges"]:
        print(f"  未成功返回的 Judge：{'、'.join(summary['invalid_judges'])}")
    if payload["anonymisation"]["residual_hints"]:
        # 报的是**被切掉一半的品牌名**（``恒生<PLATFORM>`` 这种），不是"答案里出现
        # 了某个词"。掩码后正文里出现平台词是常态——题干对象、行业分类名都在其中
        # ——按词频报会把每一组都点亮，真正被切碎的那个反倒混在里面看不出来。
        print(f"  ⚠ 有品牌名只被抹掉一半，共 {len(payload['anonymisation']['residual_hints'])} 组：")
        for hint in payload["anonymisation"]["residual_hints"][:5]:
            print(f"    {hint['comparison_id']}: {list(hint['patterns'])}")

    print("\n产物：")
    # 带前缀时实际写的是 ``<prefix>_layer1b_comparison.json``。打印时补上前缀，
    # 否则用 --prefix 做旁路验证会照着一个不存在的路径去找产物
    #（而 validity 读的是**不带前缀**的那个名字，两者本就该分开看）。
    name = f"{args.prefix}_{C.REPORT_NAME}" if args.prefix else C.REPORT_NAME
    print(f"  {Path(_resolve_layout(args).eval_dir, name)}")
    print("\n下一步：重跑 validity，让 L3B-COMPARISON 与 L3B-FAIRNESS 脱离 HOLD")
    return 0


def _live_comparison_run(client, bindings, cache):
    """返回 ``case -> {judge_id: JudgeComparison}`` 的调用闭包。"""
    def run(case):
        orders = {b.judge_id: C.presentation_order(case, b.judge_id) for b in bindings}
        outputs = {}
        for binding in bindings:
            started = time.perf_counter()
            timeout = config.comparison_timeout_for(
                binding.resolved, client.config.timeout)
            ALOG.info("compare", "比较调用开始", comparison_id=case.comparison_id,
                      judge_id=binding.judge_id, model=binding.resolved,
                      timeout=timeout)
            outputs[binding.judge_id] = C.judge_comparison(
                client, binding, case, orders[binding.judge_id], cache=cache,
                timeout=timeout)
            ALOG.info(
                "compare", "比较调用返回", comparison_id=case.comparison_id,
                judge_id=binding.judge_id, ok=bool(outputs[binding.judge_id].ok),
                tokens=(outputs[binding.judge_id].usage or {}).get("total_tokens"),
                elapsed_seconds=round(time.perf_counter() - started, 1),
                error=(outputs[binding.judge_id].error or "")[:160],
            )
            mark = "✓" if outputs[binding.judge_id].ok else "✗"
            print(f"    {case.comparison_id} {binding.judge_id} {mark}"
                  + ("" if outputs[binding.judge_id].ok
                     else f" {outputs[binding.judge_id].error[:80]}"), flush=True)
        return outputs
    return run


def _mock_comparison_run(cases):
    """占位 Judge：把候选按 run_id 逆序排出一个固定关系，只为打通链路。

    **结果不可发布**，也不进入 ``identity_map`` 之外的任何判断：它的用途是
    在没有网关时验证产物结构与 ``validity`` 的读取口径对得上。
    """
    def run(case):
        order = case.labels()
        groups = [[order[-1]], order[:-1]] if len(order) > 1 else [order]
        block = {
            "ranking_groups": groups,
            "established_relations": [
                {"better": groups[0][0], "worse": label, "reason": "占位 Judge"}
                for label in order[:-1]
            ],
            "unresolved_relations": [],
            "tradeoff": "占位 Judge，不做真实取舍说明。",
            "evidence": [],
        }
        outputs = {}
        for judge_id in ("C1",):
            outputs[judge_id] = C.JudgeComparison(
                judge_id=judge_id, model="mock", ok=True,
                per_dimension={d["dimension"]: dict(block)
                               for d in case.bundle.rubric.get("dimensions") or []},
                overall=dict(block),
                acceptability=[{"candidate": label, "meets_minimum": True,
                                "reason": "占位 Judge"} for label in order],
                prompt_hash=C.system_prompt_hash(), packet_hash="mock",
            )
        return outputs
    return run


def _assert_compare_judges(bindings, runlogs, *, allow_degraded: bool) -> None:
    """比较用的 Judge 同样必须可用、且不与任何受测 harness 同源。

    这两项在 Layer 1A 已经各有一处实现（``pipeline._assert_judges_usable`` /
    ``_assert_judges_disjoint``）。这里复用而不是重写：两处各写一份，迟早一处
    被改而另一处没有，而"哪一处漏了校验"从产物上看不出来。

    ``allow_degraded`` 与 Layer 1A 同义。比较层自 2026-10-20 起是**单评委**
    （``config.COMPARISON_JUDGE_MODELS``），所以只要求至少一位可用；
    配置回多位时，对齐判据仍按多评委逻辑走。
    """
    P._assert_judges_usable(bindings, allow_degraded=allow_degraded)
    P._assert_judges_disjoint(bindings, runlogs)
    usable = [b for b in bindings if b.resolved]
    if not usable:
        raise RuntimeError(
            "多答案比较没有可用 Judge："
            + "、".join(f"{b.judge_id}={b.resolved or '（探不到）'}" for b in bindings)
        )


def _frozen_cost(
    frozen_metrics: dict, runlog: dict | None
) -> tuple[float | None, str, bool]:
    """按**当前**价目表重算一条冻结记录的 (成本, 模型, 是否已定价)。

    输入只取冻结 JSON 里的 token 字段与冻结 runlog 的 ``agents.tokens``——
    这两样都是采集来的观测值，与价目无关。价目变了它们不变，所以重算的结果
    就等于「用新价重跑一遍 eval 会得到的成本」，而**不必真的重跑**（重跑要
    重新调评委，见 ``_load_results`` 里的说明）。
    """
    from eval_suite.layer1.metrics import estimate_cost

    telemetry = (runlog or {}).get("telemetry") or {}
    agents = (runlog or {}).get("agents") or {}
    return estimate_cost(
        frozen_metrics.get("input_tokens"),
        frozen_metrics.get("output_tokens"),
        frozen_metrics.get("cached_read_tokens"),
        str(frozen_metrics.get("harness") or ""),
        model_hint=str(telemetry.get("model") or "").strip() or None,
        subagent_tokens=agents.get("tokens"),
    )


def _load_results(layout: P.Layout, *, prefix: str = "",
                  exclusion: "TASK_EXC.Exclusion | None" = None):
    """Rebuild an :class:`EvalResults` from the frozen intermediate JSON.

    ``exclusion`` 在**装载阶段**就把指定题摘掉（``--exclude-tasks``）：records、
    题面与证据一起少，派生出来的平台均值、排名、逐题矩阵也就跟着少算那几道题。
    放在装载阶段而不是报告渲染阶段，是因为「只删行、不删参与汇总的记录」会让
    排名照旧被那几道题拖着——表上没有、结论里有，比不剔更难查。
    """
    from eval_suite.layer1.judge import Consensus, JudgeOutput
    from eval_suite.layer1.metrics import RunMetrics
    from eval_suite.scoring.results import EvalResults, RunRecord, build_evidence
    from eval_suite.scoring.scoring import DimensionScore, HardGateFinding, RunScore
    from eval_suite.ingest.testset import load_questions

    excluded = exclusion or TASK_EXC.Exclusion()
    raw = json.loads(
        _artifact_path(layout.eval_dir, "eval_results.json", prefix).read_text(encoding="utf-8")
    )
    questions = {q.task_id: q for q in load_questions() if excluded.keeps_task(q.task_id)}
    bundles, _ = P.compile_all_for_readback(questions)
    # The frozen runlogs, not a stub: the evidence sheet cites the trace workbook
    # each run was normalised from, and a stub would silently blank that column
    # on every report regenerated without re-running the evaluation.
    runlogs = {
        row["run_id"]: row
        for row in (
            json.loads(line)
            for line in (layout.runlogs / "runlogs.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
    } if (layout.runlogs / "runlogs.jsonl").is_file() else {}

    records: list[RunRecord] = []
    for item in raw["records"]:
        if not excluded.keeps_task(item["task_id"]):
            continue
        frozen_metrics = {
            k: v for k, v in item["metrics"].items() if k in RunMetrics.__dataclass_fields__
        }
        runlog = runlogs.get(item["run_id"])
        # 成本是**派生量**（token × 价目表），不是采集量，所以这里按**当前**价目
        # 重算，而不是沿用冻结 JSON 里的旧价。
        #
        # 为什么要重算：价目表一改（2026-10-13 换价），冻结的 ``cost_cny`` 立刻
        # 变成按废价算出来的数字。若照抄，``report`` 命令就会拿新标签配旧价钱——
        # 比不显示成本更糟。重算只用冻结的 token 与当前价目，**不需要重跑评委**。
        #
        # 校验过：从冻结 runlog 重算 ``metrics_from_runlog`` 得到的 token 字段与
        # 冻结值逐项相等（36/36，仅 ``efficiency_budget`` / ``efficiency_utilization``
        # 缺席，那是 evaluate 阶段另填的，不影响计价），所以重算的成本与
        # 「重跑 eval 后应得的成本」一致，不是另一种口径。
        metrics = RunMetrics(**frozen_metrics)
        metrics.cost_cny, metrics.cost_model, metrics.cost_priced = _frozen_cost(
            frozen_metrics, runlog
        )
        outputs: dict[str, JudgeOutput] = {
            judge_id: JudgeOutput.from_json(payload)
            for judge_id, payload in (item.get("judge_outputs") or {}).items()
        }
        consensus = {
            name: Consensus(**{
                k: v for k, v in row.items() if k in Consensus.__dataclass_fields__
            })
            for name, row in (item.get("consensus") or {}).items()
        }
        scores: dict[str, RunScore] = {}
        for key, payload in (item.get("scores") or {}).items():
            dimensions = [
                DimensionScore(**{
                    k: v for k, v in row.items()
                    if k in DimensionScore.__dataclass_fields__
                })
                for row in payload.get("dimensions") or []
            ]
            fields = {
                k: v for k, v in payload.items()
                if k in RunScore.__dataclass_fields__ and k != "dimensions"
            }
            # ``to_json`` flattens the findings to dicts; the scoring layer
            # reads them as objects, so restore the type on the way back in.
            fields["hardgate"] = [
                HardGateFinding(**h) for h in fields.get("hardgate") or []
                if isinstance(h, dict)
            ]
            scores[key] = RunScore(dimensions=dimensions, **fields)
        record = RunRecord(
            run_id=item["run_id"], harness=item["harness"], task_id=item["task_id"],
            runlog=runlogs.get(item["run_id"]) or {
                "batch_as_of": raw.get("batch_as_of", ""), "environment": {},
                "final_output": {}, "tool_calls": [], "errors": [], "artifacts": [],
            },
            metrics=metrics,
            validator_dims=item.get("validator_dimensions") or {},
            judge_outputs=outputs, consensus=consensus, scores=scores,
            hardgates=[HardGateFinding(**h) for h in item.get("hardgates") or []],
            failure_profile=item.get("failure_profile") or {},
            question=questions.get(item["task_id"]),
            bundle=bundles.get(item["task_id"]),
        )
        # 冻结 JSON 里可能留着“空答案也被 Judge 打过分”的旧结果。回读时按同一
        # 条答案准入门禁重新裁决，保证旧批次重生成报告后也不再把它算进均值。
        if runlog is not None and record.bundle is not None:
            admissible, admission_reason = P.answer_admission(runlog)
            if not admissible:
                # 与 ``_score_record`` 同一条分岔：跑满次数仍无可用作答的格子
                # 是「答不出来」（按 0 分收口 + 确定性门禁），其余才是「不可评」。
                # 回读时若一律走 mark_not_scorable，它会顺手清掉 hardgates，
                # 于是 eval 明明判了 P0、报告上 07 页却是空的、分也变回 None——
                # 同一份产物两个入口给出两个答案。
                gate = P.exhausted_attempts_gate(record)
                if gate is not None:
                    P.mark_exhausted_attempts(record, record.bundle, gate)
                else:
                    P.mark_not_scorable(record, record.bundle, admission_reason)
        records.append(record)

    results = EvalResults(
        batch_id=raw.get("batch_id", ""), batch_as_of=raw.get("batch_as_of", ""),
        generated_at=raw.get("generated_at", ""), questions=questions, bundles=bundles,
        records=records, judge_bindings=raw.get("judge_bindings") or [],
        prompt_version=raw.get("prompt_version", ""),
        diagnostics=raw.get("diagnostics") or {}, notes=raw.get("notes") or [],
    )
    if excluded:
        # 剔除必须留痕：报告里几处**批级**口径（Gold 覆盖题数、运行分母、
        # 待裁决清单）记的是整批的题，而本版的排名与逐题结论只看剩下的题。
        # 不写明的话，读者会拿两套分母去对账，然后怀疑报告算错了。
        results.diagnostics["本版剔除"] = {
            "任务": sorted(excluded.tasks),
            "本版任务数": len({record.task_id for record in records}),
            "批次任务数": len({str(item.get("task_id") or "") for item in raw["records"]}),
        }
    # Recompute the platform roll-up from the frozen per-run scores rather than
    # reading ``platform_summary.json``: the roll-up is derived data, and a
    # report regenerated after a fix must not keep serving the old derivation.
    results.perspectives = P.perspective_scores(
        [r.scores["P1"] for r in records if "P1" in r.scores]
    )
    results.metrics_by_harness = {
        harness: __import__("eval_suite.layer1.metrics", fromlist=["aggregate"]).aggregate(
            [r.metrics for r in records if r.harness == harness]
        )
        for harness in sorted({r.harness for r in records})
    }
    results.evidence = build_evidence(records)
    return results


def _print_rerun_summary(report: dict) -> None:
    """把 ``rerun`` 块翻译成两句人话：重发了几格、补回来几格、多花多久。

    这三件事会分别进 Layer 2 的「失败恢复」（R 信用）与「执行效率」（并入分母），
    所以必须在控制台也说出来——只在 JSON 里留一份，跑批的人不会知道分数为什么变了。
    """
    rerun = (report or {}).get("rerun") or {}
    cells = rerun.get("cells") or {}
    if not cells:
        return
    recovered = sum(1 for info in cells.values() if info.get("recovered"))
    kept = sum(1 for info in cells.values() if info.get("action") == "kept_original")
    seconds = sum(float(info.get("extra_seconds") or 0.0) for info in cells.values())
    print(f"  整题重发：{len(cells)} 格，补回 {recovered} 格"
          + (f"，保留原结果 {kept} 格" if kept else "")
          + f"，额外耗时合计 {seconds:.0f} 秒")
    print("  （重跑记录已写入 batch_report.json 的 rerun 块，"
          "并进入 Layer 2 的失败恢复与执行效率）")


def _auto_repair(args, layout, questions, runners) -> None:
    """批后自动补跑「没跑好」的格子，**一次**。

    为什么默认开：跑批留下的不合格格子（状态失败/空转、或回答短于 200 字）不是
    「答得差」，是**没有可评的数据**——留在批次里，评委只能对一段被截断的过程打分，
    动态 Gold 也生成不出来（回答过短或超时的格子尤其常见）。用户要的是「所有 agent
    的所有题都能跑完、拿到最终结果」，所以补一次是默认行为。

    **超时但产物完整不算不合格**：那种格子交给评委照样能评，重发只是把同一个答案
    再买一遍（见 ``pipeline._salvage_reason``）。所以这里的「不合格」只剩下
    「没交出可评分的东西」这一种。

    为什么只补一次：补跑用同一个窗口、同一个模型，一次没好的多半是「这题本身就这么长」，
    再补只是把成本翻倍。仍不合格的格子由 ``cmd_repair`` 如实报出来，**不装作成功**，
    也不改变本命令的退出码（补跑是补救，不是新的门禁）。

    ``--no-repair`` 关掉它；``--skip-batch`` 时也跳过（那是在复用已有 trace，
    重跑会把用户想复用的那批换掉）。
    """
    if getattr(args, "no_repair", False) or args.dry_run:
        return
    report_path = layout.traces / "batch_report.json"
    if not report_path.exists():
        print("  自动补跑：没有 batch_report.json，跳过")
        return
    _print(f"跑批后自动补跑不合格的格子（最多 {config.MAX_REPAIR_ROUNDS} 轮；"
           "--no-repair 可关）")
    report = P.repair_gaps(
        layout, questions, harnesses=runners,
        timeout=args.timeout, max_followups=args.max_followups,
        sync_deadline=args.deadline, idle_stall=args.idle_stall,
        inflight_stall=args.inflight_stall,
        approval_stall=args.dsh_approval_stall,
        redo_failed=True,
        group_rerun=(getattr(args, "repair_scope", "group") == "group"),
    )
    repair = report.get("repair") or {}
    plan = repair.get("plan") or {}
    print(f"  检查 {repair.get('cells_checked')} 格，判为不合格 {repair.get('cells_bad')} 格")
    for qid in sorted(plan, key=str):
        for harness, why in sorted(plan[qid].items()):
            print(f"    {qid} {harness:<6} {why}")
    if repair.get("skipped_reason") == "max_repair_rounds":
        print(f"  已达补跑上限（{repair.get('rounds', 0)}/{config.MAX_REPAIR_ROUNDS} 轮），"
              "本次不重发；不合格格子照原样进入评测并在报告里披露")
        ALOG.info("repair", "自动补跑跳过：已达上限",
                  rounds=repair.get("rounds"), max_rounds=config.MAX_REPAIR_ROUNDS,
                  cells_bad=repair.get("cells_bad"))
        return
    still = repair.get("still_bad") or {}
    print(f"  转好 {len(repair.get('refilled') or [])} 格 / 仍不合格 {len(still)} 格")
    for cell, why in sorted(still.items()):
        print(f"    {cell}: {why}")
    _print_rerun_summary(report)
    ALOG.info(
        "repair", "自动补跑完成", cells_checked=repair.get("cells_checked"),
        cells_bad=repair.get("cells_bad"), plan=plan,
        refilled=repair.get("refilled") or [], still_bad=still,
        rerun=(report.get("rerun") or {}),
    )


def _write_quickstart_summary(layout: P.Layout, *, prefix: str = "") -> Path | None:
    """把三条题的 Codex / Claude 结果并排写成一页，终端同时打印。

    这是 ``quickstart`` 的附加视图，不替代正式报告。数据只取已经落盘的
    ``eval_results.json``；任何缺失都退化成 ``—``，不因摘要生成失败而否定整批结果。
    """
    stem = f"{prefix}_" if prefix else ""
    source = layout.eval_dir / f"{stem}eval_results.json"
    if not source.is_file():
        return None
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None

    records = [item for item in (payload.get("records") or []) if isinstance(item, dict)]
    if not records:
        return None

    tasks: list[str] = []
    for record in records:
        task = str(record.get("task_id") or "")
        if task and task not in tasks:
            tasks.append(task)

    preferred = ["Codex", "Claude"]
    observed: list[str] = []
    for record in records:
        harness = str(record.get("harness") or "")
        if harness and harness not in observed:
            observed.append(harness)
    harnesses = [name for name in preferred if name in observed]
    harnesses.extend(name for name in observed if name not in harnesses)

    def cell(record: dict | None) -> str:
        if not record:
            return "—"
        score = (record.get("scores") or {}).get("P1") or {}
        value = score.get("official_score")
        try:
            rendered = f"{float(value):.2f}"
        except (TypeError, ValueError):
            rendered = "—"
        status = str(score.get("result_status") or "").strip()
        return f"{rendered} / {status}" if status else rendered

    lines = [
        "# Quickstart 三题结果",
        "",
        f"- 批次：`{layout.batch_id}`",
        f"- 题目数：{len(tasks)}",
        f"- 平台：{'、'.join(harnesses) if harnesses else '—'}",
        "- 分数口径：P1；正式发布前仍以 HTML / Excel 报告和门禁结论为准。",
        "",
        "| 题号 | " + " | ".join(harnesses) + " |",
        "| --- | " + " | ".join("---:" for _ in harnesses) + " |",
    ]
    for task in tasks:
        by_harness = {str(r.get("harness") or ""): r for r in records
                      if str(r.get("task_id") or "") == task}
        lines.append("| " + task + " | " + " | ".join(
            cell(by_harness.get(name)) for name in harnesses) + " |")

    out = layout.eval_dir / f"{stem}quickstart_summary.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print("\n三条题目结果（P1）：")
    print("  " + " | ".join(["题号", *harnesses]))
    for task in tasks:
        by_harness = {str(r.get("harness") or ""): r for r in records
                      if str(r.get("task_id") or "") == task}
        print("  " + " | ".join([task, *(cell(by_harness.get(name)) for name in harnesses)]))
    print(f"  摘要：{out}")
    return out


def cmd_all(args) -> int:
    _apply_reference_options(args)
    layout = _resolve_layout(args)
    _guard_staging(args)
    questions = _select(args)
    evaluated = _harnesses(args)
    runners = _batch_harnesses(args)
    gold = [h for h in runners if config.is_gold_harness(h)]
    # 分批跑 trace：题序是本批的完整题序，但只派发 --testset 那几份的题。
    dispatch = _stage_dispatch(args, questions)
    described = (f"{len(questions)} 题" if dispatch is None else
                 f"本批派发 {len(dispatch)}/{len(questions)} 题")
    _print(f"全链路：{described} × {len(evaluated)} 平台 -> {layout.root}"
           + (f"（另加 {gold[0]} 生成动态 Gold，不参评）" if gold else "（无动态 Gold）"))
    if dispatch is not None and len(dispatch) < len(questions):
        print("! 本批只跑了一部分题（分批跑 trace）：后面的评测会把还没跑的题读成"
              "「缺轨迹」。最终评测请用 `all --run-dir <本批次> --skip-batch`，"
              "或继续用 `batch` 把剩下几批 trace 跑完。", flush=True)
    P.freeze_batch_inputs(layout, questions,
                          selection=getattr(args, "selection", None))

    if not args.skip_batch:
        report = P.run_batch(
            layout, questions, harnesses=runners,
            timeout=args.timeout, max_followups=args.max_followups,
            synchronized=not args.no_sync, dry_run=args.dry_run,
            sync_deadline=args.deadline, idle_stall=args.idle_stall,
            inflight_stall=args.inflight_stall,
            approval_stall=args.dsh_approval_stall,
            dispatch_indices=dispatch,
        )
        for harness, entry in report["runners"].items():
            role = "（动态 Gold）" if entry.get("role") == "gold" else ""
            print(f"  跑批 {harness:<6} {'ok' if entry.get('ok') else 'FAILED'}{role} "
                  f"{entry.get('error', '')}")
        ALOG.info(
            "batch", "跑批结果汇总",
            runners={h: {"ok": bool(e.get("ok")), "role": e.get("role"),
                         "shards_found": e.get("shards_found"),
                         "shards_missing": e.get("shards_missing"),
                         "failed_questions": e.get("failed_questions") or [],
                         "failed": e.get("framework_failed_questions") or []}
                     for h, e in (report.get("runners") or {}).items()},
        )
        if args.dry_run:
            # 没跑批就没有 trace，后面的评测只会以「找不到工作簿」失败。
            # dry-run 的语义到派发计划为止。
            _print_dispatch_plan(report)
            print(f"trace 目录：{layout.traces}")
            return 0

        # 补跑排在编译之前：动态 Gold、覆盖率、评委包都从合并后的 trace 取数，
        # 先补齐再编译，才不用为了补跑出来的几格重编译一遍资产。
        _auto_repair(args, layout, questions, runners)

    bundles, contract = P.compile_assets(layout, questions)
    print(f"  编译 {len(bundles)} 个 bundle")

    cache = _judge_cache(args)
    results = P.evaluate(
        layout, questions, bundles, contract,
        harnesses=evaluated, mock_judge=args.mock_judge,
        allow_degraded_judge=args.allow_degraded_judge,
        judge_cache=cache,
        max_workers=getattr(args, "workers", 1),
        judge_workers=getattr(args, "judge_workers", 1),
        prefix=args.prefix,
        gold_source=args.gold_source,
        usd_cny=getattr(args, "usd_cny", None),
    )
    print(f"  评测 {len(results.records)} 条运行")
    gold_note = results.diagnostics.get("Gold对照") or {}
    print(f"  正确性Gold：{gold_note.get('生效') or '未启用'}"
          + (f"（口径 {gold_note.get('口径')}）" if gold_note else ""))
    if not args.mock_judge:
        print(f"  Judge 缓存：{cache.summary()}")

    # 准入（Layer 3A）必须排在 ``P.evaluate`` **之后**：它的输入
    # ``04_runlogs/runlogs.jsonl`` 正是 ``evaluate`` 从 trace 现算出来的
    # （见 ``pipeline.evaluate`` 里的 ``write_runlogs``）。原先放在评分之前，
    # 读到的只能是上一批残留；空目录时直接判「缺少归一化 runlog」——3A 对当前批
    # 从未真正生效。合同/资产不过关时不中断链路，报告仍然产出来供排查
    # （方案 §8.1「检查器的 FAIL 是评测资产失败，不是 Agent 得零分」）。
    ctx = A.load_context(layout.root, batch_id=layout.batch_id)
    admission_problems = A.selftest(ctx)
    if admission_problems:
        print("  准入自检未通过：")
        for problem in admission_problems:
            print(f"    ⚠ {problem}")
    admission_report = A.evaluate_batch(ctx)
    A.write_report(admission_report, layout.eval_dir, prefix=args.prefix or "layer3a")
    print(f"  准入 {admission_report.batch_readiness}"
          f"（正式评分 {'允许' if admission_report.allows_formal_scoring else '不允许'}）")

    # Layer 1B 多答案比较，位置有实质含义：它必须在"没看过绝对分"的前提下做
    # （§10.3），所以不能塞进 P.evaluate 里逐条判分时顺手比较；而 Layer 3B 要读
    # 它的产物（B-CP-000/B-FA-004），所以又必须在 validity 之前。这里它读的是
    # 已落盘的 runlog，绝对分产物虽已生成，但组装比较包时一个字段都不取
    # （见 comparison.render_comparison_message）。
    comparison_payload = None
    if not args.skip_layers and not getattr(args, "skip_compare", False):
        _print("Layer 1B 多答案匿名单盲比较")
        comparison_payload, _ = _compare(args, layout=layout, questions=questions,
                                        bundles=bundles, contract=contract)
        if comparison_payload is None:
            print("  ⚠ 本批没有可比较的组；Layer 3B 的 L3B-COMPARISON 将记 HOLD")
        else:
            # 三个 Agent 一次对比的**汇总**结论：同题最优次数、两两胜场、
            # 最低交付线达标数。它只计数不计分（§10.6），名次不参与任何加权分。
            for line in LW.console_lines(P.listwise_view(results, comparison_payload)):
                print(line)

        # Layer 1B 的评委调用也要进成本页。``P.evaluate`` 只统计了 Layer 1A 与
        # Gold；这里把比较层并进去并重新落盘，保证 ``report`` 子命令离线重出
        # HTML 时读到的仍是完整数字，而不是只算了一半。
        cost = results.diagnostics.get("评测成本")
        if cost:
            results.diagnostics["评测成本"] = UC.merge_comparison(cost, comparison_payload)
            P._dump(results, layout, prefix=args.prefix)
            merged = results.diagnostics["评测成本"]
            ALOG.info(
                "cost", "评测成本已合并 Layer 1B",
                judge_calls=sum(int(j.get("calls") or 0) for j in merged.get("judges") or []),
                judge_tokens=sum(float((j.get("tokens") or {}).get("total_tokens") or 0)
                                 for j in merged.get("judges") or []),
                totals=merged.get("totals"),
            )

        # Layer 1C 卡在这里，位置同样是实质的：它是**方案 §11.2 第 1 步**的落点
        # ——相对比较必须先封存，之后才允许读绝对分。所以它排在 compare 之后、
        # 而 compare 跑的时候 eval_results.json 虽然已经落盘，组装比较包时却一个
        # 字段都没取。顺序颠倒不会报错，只会让相对结论带上锚定效应。
        _print("Layer 1C 评分一致性复核")
        consistency_payload = _consistency(args, layout=layout, prefix=args.prefix)
        if consistency_payload["layer1b_sealed"]:
            counts = consistency_payload["summary"]["verdict_counts"]
            print("  复核结论：" + "、".join(f"{k}={v}" for k, v in sorted(counts.items())))
            actionable = consistency_payload["summary"]["actionable"]
            if actionable:
                print(f"  ⚠ 指向具体问题的异常 {actionable} 条，见 "
                      f"{CS.REPORT_NAME}（本层不改分）")
        else:
            print(f"  首轮未封存：{consistency_payload['seal_reason']}")

        # Layer 3B 的 hardgate_decided / reviews_closed 两项都要裁决记录才成立，
        # 而裁决记录只能由人造。这里只**生成待裁决清单**，不替人填结论——自动填
        # 一个默认值会让门禁通过，而那等于把"没裁决"说成"已裁决"。
        #
        # 从落盘的 ``eval_results.json`` 读而不是从内存里的 ``results``：池子里
        # 的项就是 ``adjudicate`` 会写进文件的那批，同一份来源才可能对得上号。
        results_path = layout.eval_dir / "eval_results.json"
        records = (json.loads(results_path.read_text("utf-8")).get("records") or []
                   if results_path.exists() else [])
        # 出池判据交给 ADJ：按 (运行, label) 而不是按 label。同一 label 会出现在多条
        # 运行上，按 label 筛的话为一条运行做的裁决会让另一条运行的同名候选也消失，
        # 而它没人看过。口径写在 ADJ 里，初评与重算共用同一个答案。
        existing = ADJ.load(layout.eval_dir / ADJ.FILE_NAME)
        pending_items = ADJ.pending_from_results(records, existing)
        print(f"  人工审定：待裁决 {len(pending_items)} 条"
              + (f"（已有记录 {len(ADJ.recorded_keys(existing))} 条已出池）"
                 if existing else "")
              + "；执行 adjudicate 生成清单，裁决后重跑 validity")

    # Layer 2 与 Layer 3B 都**只读**中间产物，且都不改任何普通分：Layer 2 算的是
    # 可观测执行（§12），Layer 3B 审的是评分本身可不可信（§14）。放在报告之后，
    # 是因为两者都要读 ``eval_results.json``；撤掉它们不会影响已发布的排名，
    # 只会让发布门禁退回"未评估"。
    if not args.skip_layers:
        # 与 ``process`` 子命令同一口径（``args.prefix or "layer2"``）：旁路验证
        # 不能覆盖固定名的过程分产物，理由同下面的 Layer 3B。
        quality = P.evaluate_process_quality(
            layout, cost_comparable=args.cost_comparable,
            prefix=args.prefix or "layer2",
        )
        print(f"  Layer 2 过程质量：{quality['scored_efficiency']}/{quality['runs']} 条得到效率分"
              f"，总分 {quality['totals']} 条（三个维度没全就绪时为 0 属预期）")
        ALOG.info(
            "layer2", "过程质量完成", runs=quality.get("runs"),
            scored_efficiency=quality.get("scored_efficiency"),
            totals=quality.get("totals"), path=str(quality.get("path") or ""),
        )
        contract_summary = (quality.get("process_contract") or {}).get("summary") or {}
        if contract_summary:
            print(f"    过程合同：{contract_summary.get('tasks', 0)} 道题，T/P/V/R 可评分 "
                  f"{contract_summary.get('scoring_ready', 0)} 道；效率可比被排除 "
                  f"{contract_summary.get('efficiency_excluded', 0)} 道")
        else:
            print("    过程合同：未编译（03_compiled_assets/process_contract.json 缺失）")

        # 合成口径的自检。它不依赖任何批次数据，放在这里是因为**这是唯一每次都跑的
        # 路径**：阈值/封顶/所有权这几个数一旦被改动，受影响的是全批分数，而不是
        # 某一层，所以它必须挂在会重算分数的那条链上。
        for problem in S.selftest():
            print(f"    ⚠ 合成自检：{problem}")

        ctx = V.load_context(layout.root, batch_id=layout.batch_id)
        for path in ctx.missing:
            print(f"    ⚠ 缺产物：{path}")
        validity_problems = V.selftest()
        for problem in validity_problems:
            print(f"    ⚠ 可信性自检：{problem}")
        validity_report = V.evaluate_batch(ctx)
        # ``args.prefix`` 与 ``admission``/``layer2`` 同一口径：旁路验证写的
        # ``<prefix>_layer3b_report.json`` 不该覆盖固定名的那份。否则一次
        # ``all --prefix _MOCK`` 会把正式门禁结论换成 mock 的，而出报告时按固定名读，
        # 于是报告里的门禁栏显示的是 mock 状态——旁路跑污染了正式读数，且不报错。
        V.write_report(validity_report, layout.eval_dir, prefix=args.prefix or "layer3b")
        release = validity_report.release
        print(f"  Layer 3B 可信性：{validity_report.summary['overall']}"
              f"，关键族未过 {validity_report.summary['critical_not_valid'] or '无'}")
        print(f"  发布门禁：{release['status']}"
              + (f" —— {release['degrade_note']}" if release["degrade_note"] else ""))
        ALOG.info(
            "layer3b", "可信性检查完成", overall=validity_report.summary.get("overall"),
            critical_not_valid=validity_report.summary.get("critical_not_valid") or [],
            release=release.get("status"),
        )

    # 报告排在最后：它要并列展示 Layer 1B 汇总与各层门禁（方案 §16），而这些产物
    # 都在逐条判分之后才生成。``write_reports`` 只读 ``results`` 与
    # ``05_evaluation``，不改任何分，所以放到最后不会反过来影响排名——
    # 反过来（先出报告、后汇总）才是真正的问题：报告会永远停在"没有 listwise"。
    written = P.write_reports(results, layout, prefix=args.prefix,
                              comparison=comparison_payload)

    if getattr(args, "quickstart", False):
        _write_quickstart_summary(layout, prefix=args.prefix)

    _print("完成")
    for path in written["workbooks"]:
        print(f"  工作簿：{path}")
    print(f"  HTML  ：{written['html']}")
    if written.get("three_view_html"):
        print(f"  三视角：{written['three_view_html']}")
    print(f"  中间结果：{layout.eval_dir}")
    print(f"  trace  ：{layout.traces}")
    print(f"  产物   ：{layout.artifacts}")
    print(f"  日志   ：{ALOG.LOG.path}")
    ALOG.info(
        "report", "报告已写出", workbooks=[str(x) for x in written["workbooks"]],
        html=str(written["html"]),
        three_view_html=str(written.get("three_view_html") or ""),
        eval_dir=str(layout.eval_dir),
        traces=str(layout.traces), artifacts=str(layout.artifacts),
    )
    return 0


def _add_common(parser: argparse.ArgumentParser, *, suppress: bool) -> None:
    """Register the shared options.

    ``suppress`` is used for the subparser copies: argparse applies a
    subparser's defaults *after* the top-level parse, so a subparser default of
    ``eval_out`` would silently discard a ``--out`` given before the
    subcommand.  ``SUPPRESS`` leaves the top-level value intact instead.
    """
    def default(value):
        return argparse.SUPPRESS if suppress else value

    parser.add_argument("--out", default=default(str(config.DEFAULT_OUT_DIR)),
                        help="输出根目录（默认 eval_out）")
    # 题集与配置文件从**命令行**传入（2026-10-25 用户口径）。它们原先只能靠
    # HARNESS_EVAL_TESTSET / HARNESS_EVAL_CONFIG 这两个环境变量设——那让"这一批
    # 用的是哪份题集"变成一件只能从批次产物倒推的事，同一台机器上连着跑两批不同
    # 题集时尤其危险（忘了改环境变量就会拿着上一批的题集再跑一遍，而且跑得通）。
    parser.add_argument("--config", default=default(""),
                        help="配置文件（TOML）路径；默认按顺序找 "
                             "<仓库根>/harness_config.toml、<运行根>/harness_config.toml。"
                             "优先级：命令行 > 环境变量 > 配置文件 > 内置默认")
    parser.add_argument("--testset", default=default(""),
                        help="题集工作簿（.xlsx）路径。**可传多份**，用逗号分隔"
                             "（如 --testset a.xlsx,b.xlsx）：多份会按顺序合并成一条"
                             "题序，产物仍是**一个**批次目录、一套 trace 表、一套总分"
                             "排名，不按题集各出一份结果。默认取配置里的 "
                             "paths.test_set_xlsx（同样支持逗号分隔），再退回内置默认。"
                             "工作簿结构与必填列见 README 的“输入资产”一节")
    parser.add_argument("--max-attempts", type=int, default=default(None),
                        help="每格（平台 × 题）最多派发几次，含首发；"
                             f"默认取配置（当前 {config.MAX_CELL_ATTEMPTS}）。"
                             "跑满仍不合格的格子按 --timeout-hardgate-level 定级")
    parser.add_argument("--timeout-hardgate-level", default=default(""),
                        choices=("P0", "P1"),
                        help="跑满次数仍无可用作答的定级：P0=保留该题并封顶 0 分（默认）；"
                             "P1=把该题从该平台的汇总里剔除（明细仍保留、分母单列）。"
                             "不传=用配置文件里的 trace.timeout_hardgate_level")
    parser.add_argument("--exclude-dimensions", default=default(""),
                        help="本批**不进分**的维度（逗号分隔，短名或 metric_id 都认，"
                             "如 L2_FUNCTIONAL_PATH,L2_RECOVERY）：与资产里的视角政策"
                             "叠加，命中的维度记 excluded_by_policy，不进任何视角的"
                             "加权分。用于「这一批 Layer 2 只比效率」这类临时口径")
    parser.add_argument("--run-dir", default=default(""),
                        help="复用已有的 eval_out/<ts> 目录，跳过其之前的阶段")
    parser.add_argument("--batch-id", default=default(""),
                        help="批次 ID（默认按时间戳生成）")
    parser.add_argument("--sample", type=int, default=default(0),
                        help="每轮抽样题数；0 表示全量（默认 0）")
    parser.add_argument("--select", default=default(""),
                        help="在 --sample 之后再按原始题号收窄，逗号分隔，如 8 或 1,8；"
                             "默认空=全取（题号与 runner 的 --only 同口径，1-based）")
    parser.add_argument("--sample-random", type=int, default=default(0),
                        help="在 --sample/--select 之后再**随机**抽 N 题"
                             "（0=不抽，默认）；抽中的题重排题号，本批就只跑这几题"
                             "——冒烟用，产物仍是一个批次目录、一套总分")
    parser.add_argument("--sample-seed", type=int, default=default(None),
                        help="随机抽题的种子（默认不固定，即每次不同）；"
                             "给了就是可复现的一批")
    parser.add_argument("--harnesses", "--agents", dest="harnesses",
                        default=default(""),
                        help="逗号分隔的**被测**平台/agent 子集，如 Codex,OpenClaw-Codex；"
                             "默认取配置 [eval] agents，未配置则全部启用平台。"
                             "动态 Gold 生成者不在这里——跑批会自动带上它，"
                             "如不想跑用 --no-gold")
    parser.add_argument("--no-gold", action="store_true", default=default(None),
                        help="关闭动态 Gold（默认已关闭；仅在配置启用动态 Gold 时需要）")
    parser.add_argument("--gold-source", default=default(config.GOLD_SOURCE_DEFAULT),
                        choices=list(config.GOLD_SOURCES),
                        help="正确性对照用哪一份 Gold：none=不用动态 Gold（默认）；"
                             "auto=独立重拓优先、其次动态 Gold、最后冻结 Gold；"
                             "dynamic=强制以本批动态 Gold 为准（需先启用 --gold-harness）")
    parser.add_argument(
        "--gold-harness", default=default(""),
        choices=list(dict.fromkeys(["Claude", *config.SELECTABLE_HARNESSES])),
        help="显式启用动态 Gold 并指定生成平台，如 Codex；该平台会从被测平台集合中剔除。"
             "默认不启用；启用时请同时传 --gold-source auto")
    parser.add_argument("--reference-gold", default=default(""),
                        help="Judge 参考材料工作簿；可传多份（逗号/分号分隔）。"
                             "默认空 = 跟随 --testset 的题集工作簿——题卡页的应核事实、"
                             "取数口径与量表本来就是这批的评分依据，不必另指一份")
    parser.add_argument("--no-reference-gold", action="store_true", default=default(False),
                        help="不给 Judge 注入任何参考材料（动态 Gold 仍按 --gold-source 决定）")
    parser.add_argument("--scoring-root", default=default(""),
                        help="评分引擎根：包含 config/ 打分卡、双评委合同与 runtime/ 规则引擎的资产包目录。"
                             "默认在 [paths] scoring_assets_dir 下按内容自动探测；"
                             "同族多版本共存时取版本号最大的一份")
    parser.add_argument("--correctness-ownership", default=default(""),
                        choices=("", "judge_only", "validator_only"),
                        metavar="MODE",
                        help="正确性这一维由谁判：judge_only=只用 LLM 评委（默认）；"
                             "validator_only=只用规则引擎（兼容旧资产；"
                             "新批次建议 judge_only）")
    parser.add_argument("--mock-judge", action="store_true", default=default(False),
                        help="用占位 Judge 打通链路，不调用网关；结果不可发布")
    parser.add_argument("--json", action="store_true", default=default(False),
                        help="selftest 输出 JSON")
    parser.add_argument("--allow-degraded-judge", action="store_true",
                        default=default(False),
                        help="某 Judge 无可用模型时仍继续（结果标记为降级）")
    parser.add_argument("--judge-cache", default=default(str(config.JUDGE_CACHE_DIR)),
                        help="Judge 输出缓存文件（默认 eval_out/judge_cache/judge_cache.json）")
    parser.add_argument("--refresh-judge", action="store_true", default=default(False),
                        help="忽略已有 Judge 缓存，重新调用网关（仍写入缓存）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Invest-Agent-Eval：多平台 Agent 对比评测全链路",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "一键示例：\n"
            "  python -m eval_suite quickstart   "
            "# 题号 1、2、3 × Codex/Claude，关闭动态 Gold\n"
        ),
    )
    _add_common(parser, suppress=False)

    # Subparser copies exist only so the flags are accepted after the
    # subcommand too; their defaults must not clobber the top-level values.
    def sub(name: str, help_text: str) -> argparse.ArgumentParser:
        child = sub_parsers.add_parser(name, help=help_text)
        _add_common(child, suppress=True)
        return child

    sub_parsers = parser.add_subparsers(dest="command", required=True)

    p = sub("selftest", "网关与题集自检")
    p.set_defaults(func=cmd_selftest)

    p = sub("compile", "仅编译评分资产")
    p.add_argument("--verbose", type=int, default=0, help="打印前 N 个 bundle 明细")
    p.set_defaults(func=cmd_compile)

    p = sub("batch", "仅跑批")
    p.add_argument("--timeout", type=int, default=config.TRACE_TIMEOUT_SECONDS,
                   help="单题**固定作答窗口**秒数（0 = 不限墙钟，默认 0）。"
                        "见 config.TRACE_TIMEOUT_SECONDS；不设窗口时死活由"
                        " --idle-stall / --inflight-stall 判")
    p.add_argument("--max-followups", type=int, default=2)
    _add_dispatch_flags(p)
    p.set_defaults(func=cmd_batch)

    p = sub("repair", "补跑没跑好的格子（须配 --run-dir 指向已有批次）")
    p.add_argument("--timeout", type=int, default=config.TRACE_TIMEOUT_SECONDS,
                   help="单题**固定作答窗口**秒数（0 = 不限墙钟，默认 0；"
                        "统一截止未启用时用它）")
    p.add_argument("--max-followups", type=int, default=2)
    p.add_argument("--missing-only", action="store_true",
                   help="只补分片缺失的格子；默认连状态失败/无实质回答的也补")
    p.add_argument("--force-questions", default="",
                   help="点名强制重发的题号（1-based，逗号分隔，如 13,25,49）：不管"
                        "这一格健不健康都**整题重发**一轮。用于「判据/口径改了、原来的"
                        "结果对这一家不公平」的场景（如 Codex 停在计划上曾被当成有效"
                        "作答）。这类格子按豁免记账，**不计重跑扣分**，也不占补跑轮数上限")
    p.add_argument("--force-reason", default="",
                   help="点名重发的理由；写进 batch_report.json 的 rerun 留痕与逐格"
                        " penalty_exempt_reason（不传则用内置说明）")
    _add_repair_scope_flag(p)
    _add_window_flags(p)
    p.set_defaults(func=cmd_repair)

    p = sub("merge", "只重新合并分片出 trace（不派发、不补格，须配 --run-dir）")
    p.set_defaults(func=cmd_merge)

    p = sub("eval", "仅评测（需已有 trace）")
    # ``eval`` 一直在用 ``args.prefix``，但只有 ``all`` 注册过这个参数——于是
    # ``eval`` 单独跑必然 AttributeError，而旁路验证（``--prefix _MOCK``）恰恰
    # 最需要单独重跑评测。补上这个参数，口径与 ``all`` 一致。
    p.add_argument("--prefix", default="",
                   help="产物文件名前缀（如 _MOCK）：只改本次产物名，"
                        "正式批次的 eval_results.json 一个字节都不动")
    p.add_argument("--workers", type=int, default=3,
                   help="并行评分的运行条数（默认 3，即三平台结果并发）")
    p.add_argument("--judge-workers", type=int, default=2,
                   help="单条运行内并行调用的评委数（默认 2，即双 Judge 并发）")
    p.add_argument("--usd-cny", type=float, default=config.USD_TO_CNY_RATE,
                   help="成本总账里美元折人民币的展示汇率（默认 config.USD_TO_CNY_RATE）；"
                        "只影响合计行，不改任何分币种金额或评分")
    p.set_defaults(func=cmd_eval)

    p = sub("admission", "Layer 3A 准入门禁（需已有 compile + trace）；结论写入 05_evaluation")
    p.add_argument("--prefix", default="", help="产物文件名前缀（默认 layer3a）")
    p.add_argument("--verbose", action="store_true", help="打印逐规则的状态分布")
    p.add_argument("--max-detail", type=int, default=0,
                   help="未通过检查最多列几条（默认全部）")
    p.set_defaults(func=cmd_admission)

    p = sub("process", "Layer 2 过程质量（需已有 compile + trace）；按方案 §12 计分")
    p.add_argument("--prefix", default="", help="产物文件名前缀（默认 layer2）")
    p.add_argument("--out-dir", default="",
                   help="产物目录（默认 05_evaluation）")
    p.add_argument("--cost-comparable", action="store_true",
                   help="三平台计价口径已统一时为 Cost 计分；默认不可比，仅披露（§12.4）")
    p.set_defaults(func=cmd_process)

    p = sub("validity", "Layer 3B 可信性检查与发布门禁（需已有评测中间结果）；结论写入 05_evaluation")
    p.add_argument("--prefix", default="", help="产物文件名前缀（默认 layer3b）")
    p.set_defaults(func=cmd_validity)

    p = sub("compare", "Layer 1B 多答案匿名单盲比较（需已有 compile + trace）；产物写入 05_evaluation")
    p.add_argument("--prefix", default="", help="产物文件名前缀（默认无，validity 按固定名读取）")
    p.set_defaults(func=cmd_compare)

    p = sub("consistency", "Layer 1C 评分一致性复核（需先跑 compare + eval）；只发现异常，不改分")
    p.add_argument("--prefix", default="", help="产物文件名前缀（默认无）")
    p.set_defaults(func=cmd_consistency)

    p = sub("adjudicate", "人工审定记录（方案 §15）：生成待裁决清单；本身不改任何分数")
    p.add_argument("--overwrite", action="store_true",
                   help="重建待裁决清单（默认不覆盖已有裁决记录）")
    p.set_defaults(func=cmd_adjudicate)

    p = sub("report", "仅生成报告（需已有评测中间结果）")
    p.add_argument("--prefix", default="",
                   help="报告文件名的题集标签；默认按 config.TEST_SET_XLSX 的文件名算")
    p.add_argument("--exclude-tasks", default="",
                   help="按任务ID 从这一版报告里剔除若干题（逗号/空格分隔，如 "
                        "V22-014,V22-024,LEG-018），用于剔掉轨迹串批、题面与作答"
                        "对不上的题；剔除发生在装载阶段，平台均值、排名与逐题矩阵"
                        "一并少算这几道题，各层（1B/1C/3A）明细同步摘除")
    p.set_defaults(func=cmd_report)

    p = sub(
        "manual-report",
        "回读人工修改后的 06/07 工作簿，重算并生成人工修正版 HTML（不改原 eval_results）",
    )
    p.add_argument("--perspective-one", default="",
                   help="审阅一人工修正工作簿；可省略，按文件名中的“审阅一/P1”（旧名“视角一/P1”）识别")
    p.add_argument("--perspective-two", default="",
                   help="审阅二人工修正工作簿；可省略，按文件名中的“审阅二/P2”（旧名“视角二/P2”）识别")
    p.add_argument("--manual-fix", action="append", default=[],
                   help="额外的人工修正工作簿（可重复；未指定视角时按文件名识别；"
                        "文件名里没有“审阅一/二”标记时，只给一份即按审阅一处理）")
    p.add_argument("--output", default="",
                   help="HTML 输出路径；默认 06_reports/Agent_Harness_Eval_<label>_manual_review_<batch>_main_report.html")
    p.add_argument("--prefix", default="",
                   help="读取带前缀的 eval_results.json（通常留空）")
    p.add_argument("--exclude-tasks", default="",
                   help="按任务ID 从这一版报告里剔除若干题（20 题口径用）")
    p.add_argument("--workbooks", action="store_true",
                   help="同时写出修正版 Excel 工作簿（默认只写 HTML）")
    p.add_argument("--adopt-reviewed", action="store_true",
                   help="直接采纳工作簿 03/04 的定稿分，不重放 06/07（HTML 与 "
                        "Excel 逐位对齐）；只给一份表时，该表同时供 P1/P2 使用")
    p.add_argument(
        "--p2-include-efficiency",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="审阅二是否纳入执行效率维度（默认纳入；"
             "--no-p2-include-efficiency 恢复冻结 P2 政策的排除口径）",
    )
    p.add_argument("--p1p2-tasks", default="",
                   help="P1/P2 共同视角只统计这些任务（逗号分隔任务ID）；"
                        "P0 仍按完整题集统计")
    p.set_defaults(func=cmd_manual_report)

    p = sub(
        "tri-report",
        "回读两份人工修正表，按 P0/P1/P2 三视角重算并生成独立 HTML",
    )
    p.add_argument("--perspective-one", default="",
                   help="旧审阅一人工修正工作簿（P0/P1 的评分与 HardGate 来源）")
    p.add_argument("--perspective-two", default="",
                   help="旧审阅二人工修正工作簿（P2 的评分与 HardGate 来源）")
    p.add_argument("--manual-fix", action="append", default=[],
                   help="额外的人工修正工作簿（可重复；未指定视角时按文件名识别）")
    p.add_argument("--output", default="",
                   help="HTML 输出路径；默认 <batch>/Agent_Harness_Eval_<label>_<batch>_three_perspective_report.html")
    p.add_argument("--prefix", default="",
                   help="读取带前缀的 eval_results.json（通常留空）")
    p.add_argument("--p2-source", choices=("P1", "P2"), default="P2",
                   help="P2 的评分与 HardGate 来源：P2=旧审阅二（默认），P1=做敏感性对照")
    p.add_argument("--tfp-lambda", type=float, default=10.0,
                   help="TFP 失败扣分强度 λ（默认 10；方案中仍是待校准示例值）")
    p.add_argument("--tfp-cap", type=float, default=10.0,
                   help="TFP 单平台扣分上限 Dmax（默认 10；待校准）")
    p.set_defaults(func=cmd_tri_report)

    p = sub("all", "全链路：跑批 -> 编译 -> 评测 -> 报告")
    p.add_argument("--timeout", type=int, default=config.TRACE_TIMEOUT_SECONDS,
                   help="单题**固定作答窗口**秒数（0 = 不限墙钟，默认 0）。"
                        "见 config.TRACE_TIMEOUT_SECONDS；不设窗口时死活由"
                        " --idle-stall / --inflight-stall 判")
    p.add_argument("--max-followups", type=int, default=2)
    p.add_argument("--skip-batch", action="store_true",
                   help="复用目录中已有的 trace，跳过跑批")
    p.add_argument("--no-repair", action="store_true",
                   help="跑批后不自动补跑「没跑好」的格子（默认补跑一次）")
    _add_repair_scope_flag(p)
    p.add_argument("--prefix", default="",
                   help="报告文件名的题集标签；默认按 config.TEST_SET_XLSX 的文件名")
    p.add_argument("--skip-layers", action="store_true",
                   help="跳过收尾的 Layer 2 过程质量与 Layer 3B 可信性检查")
    p.add_argument("--skip-compare", action="store_true",
                   help="跳过 Layer 1B 多答案比较与 Layer 1C 一致性复核（过程分与"
                        "报告照出）。用于「这一批不做相对比较」，或比较层网关长流"
                        "被切断、跑不动的场合")
    p.add_argument("--cost-comparable", action="store_true",
                   help="Layer 2 用：三平台计价口径已统一时为 Cost 计分（§12.4）")
    p.add_argument("--workers", type=int, default=3,
                   help="并行评分的运行条数（默认 3，即三平台结果并发）")
    p.add_argument("--judge-workers", type=int, default=2,
                   help="单条运行内并行调用的评委数（默认 2，即双 Judge 并发）")
    p.add_argument("--usd-cny", type=float, default=config.USD_TO_CNY_RATE,
                   help="成本总账里美元折人民币的展示汇率（默认 config.USD_TO_CNY_RATE）；"
                        "只影响合计行，不改任何分币种金额或评分")
    _add_dispatch_flags(p)
    # Injected by the ``quickstart`` alias; normal ``all`` is unaffected.
    p.add_argument("--quickstart", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_all)

    return parser


def _quickstart_argv(rest: list[str]) -> list[str]:
    """``quickstart`` 是 ``all`` 的一键预设，而不是第二套执行逻辑。

    默认值只在用户没有显式给出同项参数时追加，因此 ``quickstart --agents Codex``
    仍然只跑 Codex；``--gold-harness`` 一旦指定，也不会被默认的 ``--no-gold`` 覆盖。
    """
    if any(token in {"-h", "--help"} for token in rest):
        print("quickstart = all --select 1,2,3 --agents Codex,Claude "
              "--no-gold --gold-source none --timeout 1800")
        return ["all", "--help"]

    def supplied(*names: str) -> bool:
        return any(token == name or token.startswith(name + "=")
                   for token in rest for name in names)

    out = ["all", *rest, "--quickstart"]
    if not supplied("--select"):
        out += ["--select", "1,2,3"]
    if not supplied("--harnesses", "--agents"):
        out += ["--agents", "Codex,Claude"]
    if supplied("--gold-harness"):
        if not supplied("--gold-source"):
            out += ["--gold-source", "auto"]
    else:
        out += ["--no-gold"]
        if not supplied("--gold-source"):
            out += ["--gold-source", "none"]
    if not supplied("--timeout"):
        out += ["--timeout", "1800"]
    return out


def main(argv: list[str] | None = None) -> int:
    try:  # Windows 控制台/重定向默认 GBK，⚠✅⏱ 这类字符会抛 UnicodeEncodeError 打死进程
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass  # 被 pytest 之类换成 StringIO 时没有 reconfigure
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "quickstart":
        raw_argv = _quickstart_argv(raw_argv[1:])
    argv = raw_argv

    parser = build_parser()
    args = parser.parse_args(argv)
    # ``--run-dir`` 复用批次时，题集从批次自己冻结的那几本取（见
    # ``_adopt_batch_testset``）。**必须排在 ``apply_overrides`` 前面**：题集在
    # config 里是模块级常量，晚一步绑定，几十处按 ``config.TEST_SET_XLSX_LIST``
    # 取值的地方读到的仍是另一套。
    args = _adopt_batch_testset(args)
    # 命令行覆盖必须在**任何阶段读 config 之前**落地：题集、输出目录、每格机会数
    # 在 config 里是模块级常量，十几处按 ``config.XXX`` 取用。晚一步绑定，迟早就
    # 会出现"compile 用了新题集、report 还在读旧的"——而这种错在产物里看不出来
    # （序号、题号都对得上）。
    #
    # ``--judge-cache`` 的默认值是在解析器构造时按当时的 config 算出来的，
    # 所以这里要在覆盖之后重新同步一次：否则 ``--out`` 换到别的目录、缓存却还写在
    # 旧目录下，下一批会读到这一批的评委结论。
    cache_before = str(config.JUDGE_CACHE_DIR)
    try:
        config.apply_overrides(
            config_path=getattr(args, "config", "") or None,
            test_set=getattr(args, "testset", "") or None,
            scoring_root=getattr(args, "scoring_root", "") or None,
            correctness_ownership=(
                getattr(args, "correctness_ownership", "") or None
            ),
            out_dir=getattr(args, "out", "") or None,
            max_attempts=getattr(args, "max_attempts", None),
            timeout_hardgate_level=(
                getattr(args, "timeout_hardgate_level", "") or None
            ),
            gold_harness=getattr(args, "gold_harness", "") or None,
            no_gold=getattr(args, "no_gold", None),
        )
    except SET.ConfigError as exc:
        # 显式指定却读不到配置，属于"还没开跑就已经错了"：当场停，不带着内置默认
        # 跑完整批（那样产物里每一列都正常，只有参数是另一套）。
        print(f"✗ {exc}", flush=True)
        return 2
    # 本批追加排除的维度（``--exclude-dimensions``）：同样必须在任何取数之前落地，
    # 理由与题集/输出目录一样——它决定 P1/P2 的加权分，晚一步绑定就是「评测用了
    # 旧口径」。短名与 metric_id 都认，统一翻成 metric_id 存。
    config.EXTRA_EXCLUDED_DIMENSIONS = tuple(
        config.to_metric_id(piece) or piece
        for piece in re.split(r"[,\s，、]+",
                              str(getattr(args, "exclude_dimensions", "") or ""))
        if piece
    )
    if str(getattr(args, "judge_cache", "")) == cache_before:
        args.judge_cache = str(config.JUDGE_CACHE_DIR)
    _print_config()
    ALOG.info(
        "main", "启动 run_harness_eval",
        command=getattr(args, "command", ""), argv=list(sys.argv if argv is None else argv),
        cwd=str(Path.cwd()), out=str(getattr(args, "out", "")),
        run_dir=str(getattr(args, "run_dir", "")),
    )
    started = time.perf_counter()
    try:
        code = args.func(args)
    except SystemExit as exc:
        ALOG.info("main", "命令以 SystemExit 结束", code=exc.code)
        raise
    except BaseException as exc:  # noqa: BLE001 - 记录后再抛出，保持原退出码
        ALOG.exception("main", exc, command=getattr(args, "command", ""))
        raise
    else:
        ALOG.info(
            "main", "命令结束", code=code,
            elapsed_seconds=round(time.perf_counter() - started, 1),
        )
        return code
    finally:
        ALOG.LOG.close()


if __name__ == "__main__":
    raise SystemExit(main())
