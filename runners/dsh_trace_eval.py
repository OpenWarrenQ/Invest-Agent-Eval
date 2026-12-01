#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
评测题集 · dsh 全链路 Trace 采集脚本
====================================

`codex_trace_eval.py` 的 dsh 版本：同一套 12 题、同一套 Excel 列与 sheet、同样的
产物收集与澄清续答口径，只把底层执行器从 `codex exec` 换成 dsh 的 **agent
preset**。

    题目 → dsh web RPC（session/create + session/prompt，agentPreset=<preset>）
         → 轮询 session/page 采集事件流 → session/projections 取 token
         → 汇总成 Excel

**每题都是独立的 dsh session**（每题一次 `session/create`，不共享上下文）。

为什么要自己起一个 dsh web 服务
--------------------------------
dsh 的 headless 一次性执行器（`dsh --profile headless "任务"`，也就是 `codex exec`
的对位物）**无法组合 agent preset**：它创建 agent 时不带 agentPreset，并且会直接
拒绝接管 preset 会话（源码 `dsh-headless/lib/index.js` 的 `assertAdoptable`：
`session "…" runs under agent preset "…", which the one-shot runner does not compose`）。
实测也确实跑出来的是通用编码智能体，不是 preset 人设。

唯一会挂载 agent-preset 注册表的 profile 是 **web**。所以本脚本走 web 的 RPC：

    POST /api/<namespace>/<method>
    {"type":"client-request","rpcId":"…","method":"…","payload":{"args":{…}}}

脚本自己拉起一个 `dsh --profile web --no-open --port 0`（随机端口），从它打印的
`http://127.0.0.1:PORT/?token=…` 里拿启动令牌，用该令牌换签名 cookie 完成鉴权。
**全程不读、不解析任何凭据文件**——令牌是进程内内存里的启动令牌。

也可以用 `--base-url/--token` 复用你已经在跑的服务（例如 127.0.0.1:3080），
但启动令牌是每进程内存态，需要你把控制台打印的 `?token=…` 整条 URL 给过来。

agent preset 的一个改动（重要）
-----------------------------
agent 人设要求「Skill 分流」时用 `ask_user_question` 先向用户确认，而 agent preset 里
这个工具是 **legacy 阻塞版**（`dsh-tool-ask-user` 的 `mode` 默认 `legacy`，schema
里没有 `timeout` 参数）。阻塞版靠**已连接的浏览器客户端**在 waterfall 上作答——
脚本不是浏览器客户端，会**永久卡在提问上**（实测：探针跑 600 秒，tool/call 之后
再无任何事件）。

改法是把该工具切成 **timed 版**（`{mode: timed, timeout: N}`）：等待窗口一过，
工具返回 `{pending:true}`，该提问在 `session/projections` 里变成 `userQuestions.
active[].state == "continued"`，之后就能用 `userQuestions/answer` 远程作答，
答复会作为 user message 注入同一个 session，agent 继续把活干完。

因此脚本会在运行期**派生一份 preset**（读你当前的 agent preset yml，
改 preset id 为 `harness-eval`、给 `tool-ask-user` 加上 timed 配置），生成在
`$DSH_HOME/profiles/<profile>/<run目录名>-<pid>-harness-eval-preset.cordis.yml`，
再通过 `--patch` overlay 挂上去。**文件名带 run 目录与进程号**，因为跑批是
「一题一平台一个进程」并发发出去的，固定名会让两个 DSH 进程互相截断对方的
preset（详见 :func:`eval_preset_path`）。生成的 preset 必须在 profile 目录下——
`cordis:include` 会把被包含文件所在目录设成模块解析基址，放别处
`@deepseek-ai/*` 全部 import 失败。

生成的文件默认在脚本退出时删除（`--keep-generated` 可保留）。它**不会**影响你
自己那份 preset 文件，也不会被 `cordis.patch.yml` 引用。

每次运行都从你当前的 preset 重新派生，所以 agent preset 升级后脚本自动跟着走。

还有一个坑：timed schema 会把 `timeout` 参数暴露给模型，而工具源码里
`if (timeout !== -1)` 才走 `askTimed`——**模型传 -1 就走阻塞路径**，同样永久
挂起（实测 q05：模型判断「需要先确认」传了 `timeout: -1`，卡满 30 分钟）。
这种提问在 projections 里是 `state == "open"`（工具没返回），而
`userQuestions/answer` 只认 `continued`（查不到直接 return false），脚本没法
替它作答。所以：

1. 派生 preset 时往人设末尾追加一条约束，禁止传 -1（`--no-ask-timeout-note`
   可关掉——关掉能保留模型原始行为，代价是偶发挂起）；
2. 兜底看门狗：提问挂着待答（`open` 或已翻 `continued` 但事件流没动）连续超过 `--open-stall` 秒（默认 300）就放弃等待，
   该题状态记为「澄清挂起」，不再白等整个 `--timeout`。
3. 但 `open` 只是挂起的一种形状。20261010 q03 实测：提问已经变成 `continued`、
   脚本也投出去了答复（轮次=2），**父会话此后再没有新事件**（60 条事件的最后一条
   落在 217 秒），而 ⓪ 号看门狗的前提是「连续处于 open」，投完答复 open 就消失了，
   够不着——于是脚本白等到 1800 秒 `--timeout` 才收。同一个批次里 q04/q07/q08
   的最后一个事件都贴着收工时刻（静默 <1s），说明这是挂起而不是慢。
   所以再加一道**与澄清状态无关**的看门狗：事件流静默超过 `--idle-stall` 秒就按
   现状收工，状态记「空转无进展」。默认 0（关闭，保持原始行为），跑批管线会显式
   传值——它决定的是「同一道题三个平台能各用多长时间」，必须三家同刻截止才可比。

采集到的列（与 codex 版逐列对齐，便于横向对比）
-----------------------------------------------
序号 / 问题 / 开始时间 / 结束时间 / 总耗时(秒) /
输入Token / 输出Token / 缓存Token(读) / 缓存Token(写) / 推理Token / 总Token /
工具调用数 / 调用工具名 / 工具入参 / 工具返回 /
调用Skill名 / 提及Skill名 / 子Agent输入 / 子Agent输出 /
最终输出 / 产物文件路径 / 状态 / 错误信息 / Thread ID / 轮次 / 原始事件文件

口径差异（dsh 与 codex 的用量字段不同名，这里如实映射）：

- **输入Token** = `uncachedInputTokens`（**不含**缓存命中部分；codex 的
  `input_tokens` 是含缓存的，两个脚本这一列不可直接比大小，看总Token 更稳）
- **缓存Token(读/写)** = `cacheReadTokens` / `cacheWriteTokens`
- **总Token** = 未缓存输入 + 缓存读 + 缓存写 + 输出
- **推理Token** = 事件流里出现 `reasoningTokens` 时累加，dsh 多数路径不上报则为 0
- **Thread ID** 列填 dsh 的 session id（`session-<uuid>`），语义对位 codex 的 thread id
- **轮次** = 本会话实际驱动的用户轮数（首轮 + 澄清续答轮数）

调用 Skill 的判定（硬证据，比 codex 版更干净）
---------------------------------------------
dsh 里 skill 是通过 `skill` 工具加载的，参数形如 `{"name":"harness-stock-analysis"}`，
同时会读到 `<preset>/skills/<name>/…` 的路径。两者任一命中即算「调用」；
正文里出现但没加载的 `harness-*` 名字只进「提及Skill名」列。

用法
----
    python runners/dsh_trace_eval.py                     # 跑全部题目（默认读 testset.xlsx）
    python runners/dsh_trace_eval.py --only 1,2,3        # 只跑第 1/2/3 题
    python runners/dsh_trace_eval.py --preflight         # 探针题：确认取数工具真的跑通了
    python runners/dsh_trace_eval.py --questions-xlsx 我的题.xlsx
    python runners/dsh_trace_eval.py --max-followups 0   # 关闭澄清自动续答（复现原始行为）
    python runners/dsh_trace_eval.py --max-subagent-recoveries 0  # 关闭「子 Agent 不回灌」自救
    python runners/dsh_trace_eval.py --continue-reply "…"  # 自定义「被输出长度上限截断」后的续写指令
    python runners/dsh_trace_eval.py --base-url http://127.0.0.1:3080 --token <启动令牌>
    python runners/dsh_trace_eval.py --keep-generated    # 保留派生的 harness-eval preset

输出
----
- `dsh_trace_<时间戳>.xlsx`     汇总表（「汇总」「工具调用明细」「思考与计划」「子Agent明细」「子Agent工具调用明细」「诊断」）
- `dsh_runs/qNN.jsonl`          每题原始事件流（session/page 的原始 event 记录）
- `dsh_runs/qNN.meta.json`      每题的 session id、时间、projections 快照
- `dsh_artifacts/qNN/`          每题文件产物

目录刻意与 codex 版的 `runs/` `artifacts/` 分开——两个脚本题目编号相同，
共用目录会互相覆盖原始事件流（用 `--run-dir/--artifact-dir` 可改回）。
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

try:
    import openpyxl
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
except ImportError:
    sys.exit("缺少依赖：pip install openpyxl")

# ---------------------------------------------------------------------------
# 测试集（12 题，与 codex_trace_eval.py 完全一致）
# ---------------------------------------------------------------------------
QUESTIONS: list[str] = [
    "恒生电子最新股价",
    "招商轮船 601872 分红历史 现金分红 派息 历年",
    "按最近一个完整交易日收盘数据，筛选A股中滚动市盈率大于0且低于20倍的股票；"
    "剔除ST、停牌及数据缺失标的，并说明结果是否截断。",
    "今天盘面有什么值得注意的？",
    "汇总恒生电子近一个月发布的公告，并按事项类型分类。",
    "把下面这段合成财务摘要转成Markdown表格：2025年营业收入819.32亿元，同比增长12.4%；"
    "归母净利润186.74亿元，同比增长15.1%；经营现金流净额205.60亿元；"
    "毛利率76.3%，同比提升0.8个百分点；期末合同负债95.20亿元。",
    "阿里巴巴最新财报与市场预期相比如何？",
    "对比宁德时代、比亚迪近8季度盈利趋势并解释差异",
    "AI Agent 正在重构海外互联网的信息获取与网页交互方式。请做一份行业深度分析，"
    "评估它对互联网商业模式与广告/支付价值链的冲击：\n"
    "- 在 Agent 能结构化访问网页、自主筛选内容的前提下，哪些互联网细分环节"
    "（内容变现、信息分发、广告投放与计费、反作弊、SEO 等）受冲击最直接，机制会向什么方向演变？\n"
    "- Agent 发起的交易（Agentic Commerce）对广告与支付链路意味着什么——"
    "是打开增量空间，还是对现有变现与支付费率（take rate）形成替代/效率挤压？请给出你自己的判断与依据。\n"
    "- 落到公司层面（谷歌、Meta、AppLovin 等）：哪些公司的广告/交易业务已显现受益，"
    "哪些以搜索/信息流广告为核心收入的平台可能面临结构性压力？\n"
    "请结合 2026 年实际进展与数据展开，给出明确结论。",
    "先查昨天的龙虎榜；若昨天不是交易日，则查询最近一个已披露交易日的龙虎榜，"
    "并总结机构席位和游资席位的主要动向。",
    "查找宁德时代2026年一季报业绩解读会的完整纪要；如无法获得完整版本，"
    "列出已找到的权威材料、覆盖范围和缺失部分。",
    "筛选半导体行业ETF：最近完整交易日日成交额超过5亿元、可得的最新跟踪误差小于0.2%；"
    "列出基金代码、名称、规模、成交额、跟踪指数和数据日期。",
]

CELL_LIMIT = 32000  # Excel 单元格上限 32767，留点余量

# ---------------------------------------------------------------------------
# agent preset 派生
# ---------------------------------------------------------------------------
EVAL_PRESET_ID = "harness-eval"
EVAL_PRESET_FILE = "harness-eval-preset.cordis.yml"


def eval_preset_path(profile_dir: str, run_dir: str) -> str:
    """派生的 eval preset 文件路径——**按 run_dir 取唯一名**，不是固定名。

    为什么不能固定名：`_dispatch_group()` 是「一题一平台一个进程」并发发出去的，
    补跑批还会同时存在原始批的残留。两个 DSH 进程共用一个固定文件名，后起的那个
    `open(...,"w")` 直接把先起的那份**截断重写**——先起的进程读到的 preset 变成
    别人的，或读到半截文件，而两侧都"正常"跑完，谁错了看不出来。收工时的
    `os.remove()` 同理：先收工的删掉正在被另一进程 include 的文件，后收工的
    再删一次就报 `WinError 2`（实测 verify5 就报了这个）。挂上 run_dir 的 basename
    与 pid，每个进程各占一份，互不踩。

    仍必须落在 profile 目录里：`cordis:include` 把**被包含文件所在目录**设为模块
    解析基址，挪到别处 `@deepseek-ai/*` 会全部 import 失败（实测）。
    """
    tag = os.path.basename(os.path.normpath(run_dir)) or "run"
    tag = re.sub(r"[^0-9A-Za-z_.-]", "_", tag)
    return os.path.join(profile_dir, f"{tag}-{os.getpid()}-{EVAL_PRESET_FILE}")


PRESET_PLUGIN = "'@deepseek-ai/dsh-agent-preset'"


def dsh_home() -> str:
    return os.environ.get("DSH_HOME") or os.path.expanduser("~/.dsh")


def find_source_preset(profile_dir: str) -> str:
    """在 profile 目录里找出声明了 agent preset 的那个 yml。

    不写死文件名（用户可能改名），按内容找：顶层行里出现
    `name: '@deepseek-ai/dsh-agent-preset'` 的就是。

    **必须排除上一轮派生的那些**（``EVAL_PRESET_FILE`` 家族）。派生文件就落在同一个
    profile 目录里，内容同样含 ``PRESET_PLUGIN``，而且比源文件还大（多挂了 eval
    的 include 与 patch），于是「取最大的那个」会稳稳地选中它——下一轮就以自己
    上一轮的产物为源再派生一次，人设块的位置断言随即崩掉。正常收工会删掉派生文件，
    只有 ``--keep-generated`` 或上一次崩溃才留得下来，所以这个坑平时看不出来。
    派生名带 run_dir/pid 前缀（见 :func:`eval_preset_path`），所以按后缀匹配整个家族，
    不能只比对固定名——并发补跑时别人留下的那份同样不能当源。
    """
    hits: list[str] = []
    for pat in ("*.yml", "*.yaml"):
        for p in glob.glob(os.path.join(profile_dir, pat)):
            base = os.path.basename(p)
            if base.startswith(("cordis.yml", "cordis.patch.yml")):
                continue
            if base.endswith(EVAL_PRESET_FILE):
                continue
            try:
                with open(p, encoding="utf-8", errors="replace") as f:
                    if PRESET_PLUGIN in f.read():
                        hits.append(p)
            except OSError:
                continue
    if not hits:
        sys.exit(f"在 {profile_dir} 里找不到 agent preset 文件"
                 f"（内容含 {PRESET_PLUGIN} 的 yml）。请先跑 install.ps1 -Target dsh。")
    # 多个时取最大的那个（agent preset 通常最大）
    hits.sort(key=lambda p: os.path.getsize(p), reverse=True)
    return hits[0]


PERSONA_ASK_NOTE = """\
### 澄清提问的工具约束（无交互环境）

本会话没有可交互的用户界面。调用 `ask_user_question` 时，`timeout` 参数必须省略或传正整数秒（例如 60）；**禁止传 -1**——传 -1 会让该工具转入阻塞等待，在无 UI 环境下永久挂起，整轮任务都会卡死。"""


PERSONA_APPROVAL_NOTE = """\
### 提权审批的工具约束（无交互环境）

本会话没有可交互的用户界面，**没有任何人能批准提权**。`pwsh` / `bash` 的 `sandbox_permissions` 参数会触发一次人工审批；这个审批要么直接被拒，要么（策略为 `ask` 时）一直挂着直到整轮任务被判定为无进展而收工——后者更糟，连被拒绝的反馈都拿不到。

因此：**禁止设置 `sandbox_permissions`**（保持缺省）。如果沙箱拒绝了某条命令（例如 Windows 下报 `SetNamedSecurityInfoW failed`、`grantWrite(...)`），改用同一目录下允许的 `read` / `write` / `edit` / `glob` / `grep` 工具完成任务；确实必须执行命令时，改写命令让它落在工作区内，而不要申请提权。"""


def _inject_persona_notes(lines: list[str], notes: list[str]) -> None:
    """把若干条 note 依次追加到 persona 的 `prefix: |` 块标量末尾（原地改 lines）。"""
    for note in notes:
        _inject_persona_note(lines, note)


def _inject_persona_note(lines: list[str], note: str) -> None:
    """把 note 追加到 persona 的 `prefix: |` 块标量末尾（原地改 lines）。"""
    pi = [i for i, l in enumerate(lines) if re.match(r"^\s*prefix: \|\s*$", l)]
    assert pi, "preset 里找不到 persona 的 `prefix: |` 块"
    p = pi[0]
    pindent = len(lines[p]) - len(lines[p].lstrip())
    # 块标量到「第一行缩进 <= prefix 所在缩进的非空行」为止
    end = len(lines)
    for j in range(p + 1, len(lines)):
        if lines[j].strip() and (len(lines[j]) - len(lines[j].lstrip())) <= pindent:
            end = j
            break
    cindent = " " * (pindent + 2)
    lines[end:end] = [""] + [
        f"{cindent}{ln}" if ln else "" for ln in note.split("\n")
    ]


def derive_preset_text(text: str, new_id: str, ask_mode: str, ask_timeout: int,
                       persona_notes: list[str] | None = None) -> str:
    """把原 agent preset 文本改成派生版：换 preset id + 给 tool-ask-user 加配置。

    纯文本行级改写（不引入 yaml 依赖）：preset 文件由 install.ps1 机器生成，
    结构稳定；这里每一步都带断言，形状变了就直接报错，不会静默改坏。
    """
    lines = text.split("\n")

    # ① 定位 preset 行：`name: '@deepseek-ai/dsh-agent-preset'` 前最近的那条顶层 `- id:`
    name_idx = [i for i, l in enumerate(lines) if l.strip().startswith("name:") and PRESET_PLUGIN in l]
    assert name_idx, "preset 文件里找不到 dsh-agent-preset 行"
    ni = name_idx[0]
    row_idx = [i for i in range(ni) if lines[i].startswith("- id: ")]
    assert row_idx, "preset 行前找不到顶层 `- id:` 行"
    ri = row_idx[-1]
    old_row_id = lines[ri][len("- id: "):].strip()

    # ② config.id：preset 行之后第一条 `    id: xxx`
    cfg_idx = [i for i in range(ri + 1, len(lines)) if re.fullmatch(r"    id: \S+", lines[i])]
    assert cfg_idx, "preset 行后找不到 `    id:` 配置行"
    ci = cfg_idx[0]
    old_preset_id = lines[ci][len("    id: "):].strip()

    lines[ri] = f"- id: preset-{new_id}"
    lines[ci] = f"    id: {new_id}"

    # ③ tool-ask-user：切成 timed，避免非交互下永久卡在澄清
    ask_idx = [i for i, l in enumerate(lines) if l.strip() == "- id: tool-ask-user"]
    assert ask_idx, "preset 里找不到 tool-ask-user"
    ai = ask_idx[0]
    assert lines[ai + 1].strip().startswith("name:"), f"tool-ask-user 下一行不是 name：{lines[ai+1]!r}"
    assert not lines[ai + 2].strip().startswith("config:"), \
        "tool-ask-user 已经有 config，脚本的插入位置需要更新"
    # 条目的键要跟 `- id:` 里的 id 对齐，即比 `- ` 多两格
    indent = " " * (len(lines[ai]) - len(lines[ai].lstrip()) + 2)
    lines[ai + 2:ai + 2] = [
        f"{indent}config:",
        f"{indent}  mode: {ask_mode}",
        f"{indent}  timeout: {ask_timeout}",
    ]

    # ④ persona 里补一句工具约束（timed schema 会把 `timeout` 暴露给模型，而 -1
    #    是阻塞路径，见 run_query 里的 ⓪）
    if persona_notes:
        _inject_persona_notes(lines, persona_notes)

    derived = "\n".join(lines)
    _validate_yaml(derived)
    print(f"  派生 preset：{old_row_id} / {old_preset_id} → {new_id}"
          f"（tool-ask-user: {ask_mode}, timeout={ask_timeout}s）")
    if persona_notes:
        print(f"  人设追加 {len(persona_notes)} 条工具约束（无 UI 环境）")
    return derived


def _validate_yaml(text: str) -> None:
    """best-effort 校验：能解析才算改对了（缺 pyyaml 就跳过）。"""
    try:
        import yaml
    except ImportError:
        return

    class _Loose(yaml.SafeLoader):
        pass

    # preset 里用 !!js 写 `disabled: process.platform === 'win32'`，原样收下
    _Loose.add_multi_constructor(
        "tag:yaml.org,2002:js", lambda loader, suffix, node: None)

    try:
        rows = yaml.load(text, Loader=_Loose)
    except Exception as exc:
        sys.exit(f"派生的 preset 不是合法 YAML，请检查源文件格式：{exc}")
    if not isinstance(rows, list) or not rows:
        sys.exit("派生的 preset 顶层不是插件行列表，请检查源文件格式。")


def build_eval_preset(profile: str, ask_mode: str, ask_timeout: int,
                      run_dir: str, persona_notes: list[str] | None = None,
                      approval_mode: str = "deny") -> tuple[str, str, str]:
    """生成派生 preset + patch overlay。

    Returns: (preset_id, patch_path, generated_preset_path)
    """
    profile_dir = os.path.join(dsh_home(), "profiles", profile)
    if not os.path.isdir(profile_dir):
        sys.exit(f"profile 目录不存在：{profile_dir}")

    src = find_source_preset(profile_dir)
    print(f"  源 preset：{src}")
    with open(src, encoding="utf-8", errors="replace") as f:
        text = f.read()

    derived = derive_preset_text(text, EVAL_PRESET_ID, ask_mode, ask_timeout,
                                 persona_notes)

    # 派生文件必须落在 profile 目录：cordis:include 把被包含文件所在目录设为模块
    # 解析基址，放到别处 @deepseek-ai/* 会全部 import 失败（实测）。
    gen_path = eval_preset_path(profile_dir, run_dir)
    with open(gen_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(derived)

    patch_path = os.path.join(run_dir, "_eval.patch.yml")
    url = "file:///" + gen_path.replace("\\", "/")
    with open(patch_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(
            "# 由 dsh_trace_eval.py 自动生成：挂载派生的 harness-eval preset\n"
            "- insert:\n"
            f"    - id: preset-{EVAL_PRESET_ID}-source\n"
            "      name: cordis:include\n"
            "      config:\n"
            f"        path: {url}\n"
        )
        if approval_mode == "deny":
            # 审批策略改成 never：`dsh-user-approval` 的 `decide()` 在派发 waterfall
            # **之前**就短路成 "rejected"，模型立刻拿到「沙箱拒绝」的结果而不是挂起。
            #
            # 为什么非改不可：`permission` 预设表的 `workspace-write` 写死了
            # `approval: ask`，而 `pinInitialPermission()` 会用预设表覆盖插件默认值
            # （会话事件流里就是 `permission/preset {workspace-write}` 紧跟
            # `approval/policy {ask}`），所以只能从 patch 里改。
            #
            # 代价：`dsh-user-approval` 在 web profile 里没有第二条分配线（宿主只
            # 装了面板 `dsh-client-ui-approval`，面板自己不做拦截），于是 no-answerer
            # 时 waterfall 会一直排队；即便 harness 自己去订阅 `$events` 流，也只会
            # 从「静默挂起 300s」变成「反过来给模型放行提权」，两个都不该出现在评测里。
            #
            # **两行必须同时改**，这是踩过的坑：`PermissionPresetService` 构造函数里
            #
            #   const inferredDefault = this.derive(EMPTY_KNOBS);
            #   const defaultPreset = config.defaultPreset.get() ?? inferredDefault;
            #   if (defaultPreset === "custom") throw new Error(...)
            #
            # 而 `derive()` 拿 `ctx.shell.sandboxMode`（= DSH_PERMISSION_MODE ??
            # 'workspace-write'）和 `ctx.approval.config.policy` 去预设表里比对。只把
            # 预设表改成 never、却把 approval 的 policy 留在 'ask'，就是拿
            # (workspace-write, ask) 去一张只有 never 的表里找——找不到，`inferredDefault`
            # 落成保留值 "custom"，构造函数直接抛错，**整个 permission 插件不激活**
            # （`_dsh_web.log` 里 "1 entry did not activate"）。后果：预设表消失、
            # sandbox/mode 事件消失、审批超时文案找不到，评测的沙箱前提被悄悄换掉。
            # 把 approval 的 policy 一起 patch 成 never，两边同向，（sandbox, never）
            # 在表里稳稳命中。
            f.write(
                "\n# 审批策略改为 never（两行必须同改，理由见 build_eval_preset 注释）。\n"
                "# 只改预设表不改 policy，构造函数拿 (workspace-write, ask) 查不到表项，\n"
                "# inferredDefault 落成 'custom' 抛错，整个 permission 插件不激活。\n"
                "- id: approval\n"
                "  name: '@deepseek-ai/dsh-user-approval'\n"
                "  config:\n"
                "    policy: never\n"
                "- id: permission\n"
                "  name: '@deepseek-ai/dsh-permission-presets'\n"
                "  config:\n"
                "    presets:\n"
                "      read-only:\n"
                "        sandbox: read-only\n"
                "        approval: never\n"
                "      workspace-write:\n"
                "        sandbox: workspace-write\n"
                "        approval: never\n"
                "      danger-full-access:\n"
                "        sandbox: danger-full-access\n"
                "        approval: never\n"
            )
            print("  审批策略：patch 覆盖 approval.policy 与 permission 预设表 → approval: never")
    return EVAL_PRESET_ID, patch_path, gen_path


# ---------------------------------------------------------------------------
# 测试集读取
# ---------------------------------------------------------------------------
def load_questions_from_excel(path: str) -> list[str]:
    """从 xlsx 读取测试集：取表头为 query 的那一列；无表头则取第一列。"""
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb[wb.sheetnames[0]]
        rows = [r for r in ws.iter_rows(values_only=True)]
    finally:
        wb.close()

    if not rows:
        return []

    header = [str(c).strip().lower() if c is not None else "" for c in rows[0]]
    if "query" in header:
        ci, data = header.index("query"), rows[1:]
    else:
        ci, data = 0, rows          # 没有表头，整列当数据

    out: list[str] = []
    for r in data:
        v = r[ci] if ci < len(r) else None
        if v is None:
            continue
        s = str(v).strip()
        if s:
            out.append(s)
    return out


# ---------------------------------------------------------------------------
# dsh 可执行文件定位 / 进程工具
# ---------------------------------------------------------------------------
def resolve_dsh() -> str:
    """按优先级定位 dsh 可执行文件。"""
    env_bin = os.environ.get("DSH_BIN")
    if env_bin and os.path.exists(env_bin):
        return env_bin
    for name in ("dsh.cmd", "dsh.exe", "dsh"):
        p = shutil.which(name)
        if p:
            return p
    sys.exit("找不到 dsh 可执行文件，请用环境变量 DSH_BIN 指定绝对路径。")


def kill_tree(pid: int) -> None:
    """杀掉进程及其子进程（Windows 用 taskkill /T）。"""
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


# ---------------------------------------------------------------------------
# dsh web RPC 客户端
# ---------------------------------------------------------------------------
class DshError(RuntimeError):
    pass


class DshClient:
    """dsh web 的 JSON-RPC 封装。

    信封：{"type":"client-request","rpcId":…,"method":"<namespace>/<method>",
           "payload":{"args":{…}}}
    响应：{"type":"server-response","rpcId":…,"result":{"ok":true,"value":…}}
      或  {"…","result":{"ok":false,"error":{"code","message","details"}}}
    """

    def __init__(self, base: str, cookie: str | None = None, verbose: bool = False):
        self.base = base.rstrip("/")
        self.cookie = cookie
        self.verbose = verbose
        self._n = 0

    def rpc(self, endpoint: str, args: dict, timeout: int = 180) -> dict:
        self._n += 1
        body = json.dumps({
            "type": "client-request",
            "rpcId": f"dsh-trace-{int(time.time() * 1000)}-{self._n}",
            "method": endpoint,
            "payload": {"args": args},
        }).encode("utf-8")
        req = urllib.request.Request(f"{self.base}/api/{endpoint}", data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        if self.cookie:
            req.add_header("Cookie", self.cookie)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                env = json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:400]
            return {"ok": False, "error": {"code": f"http/{e.code}", "message": detail}}
        except Exception as exc:
            return {"ok": False, "error": {"code": "transport", "message": f"{type(exc).__name__}: {exc}"}}
        return env.get("result", env)

    def call(self, endpoint: str, args: dict, timeout: int = 180):
        """成功返回 value，失败抛 DshError。"""
        r = self.rpc(endpoint, args, timeout=timeout)
        if not r.get("ok"):
            err = r.get("error") or {}
            raise DshError(f"{endpoint} 失败 [{err.get('code')}] {err.get('message')}")
        return r.get("value")

    # -- 具体端点 ---------------------------------------------------------
    def create_session(self, cwd: str, agent_preset: str) -> str:
        v = self.call("session/create", {"request": {"cwd": cwd, "agentPreset": agent_preset}})
        return v["sessionId"]

    def prompt(self, session_id: str, text: str) -> None:
        self.call("session/prompt", {"request": {
            "requestId": f"req-{int(time.time() * 1000)}",
            "sessionId": session_id,
            "mode": "queue",
            "content": [{"type": "text", "text": text}],
        }})

    def events(self, session_id: str) -> list[dict]:
        """拉全量事件。throughSeq 超过游标时从报错里解析真实游标再重试。"""
        def page(through: int) -> dict:
            return self.rpc("session/page", {"request": {
                "address": {"kind": "session", "sessionId": session_id},
                "throughSeq": through,
                "maxMessages": 100000,
            }})

        r = page(10 ** 9)
        if not r.get("ok"):
            m = re.search(r"past cursor (\d+)", (r.get("error") or {}).get("message", ""))
            if not m:
                raise DshError(f"session/page 失败：{r.get('error')}")
            r = page(int(m.group(1)))
        if not r.get("ok"):
            raise DshError(f"session/page 失败：{r.get('error')}")
        return [rec["event"] for rec in (r.get("value") or {}).get("records", [])]

    def projections(self, session_id: str) -> dict:
        v = self.call("session/projections", {"request": {"sessionId": session_id}})
        return v.get("values") or {}

    def answer_question(self, session_id: str, call_id: str, answer: dict):
        return self.call("userQuestions/answer", {
            "agentId": session_id, "callId": call_id, "answer": answer,
        })


# ---------------------------------------------------------------------------
# dsh web 服务生命周期
# ---------------------------------------------------------------------------
class DshServer:
    """自起一个 dsh web 进程（随机端口），换到签名 cookie。"""

    def __init__(self, dsh_bin: str, profile: str, patch: str, log_path: str):
        self.dsh_bin = dsh_bin
        self.profile = profile
        self.patch = patch
        self.log_path = log_path
        self.proc: subprocess.Popen | None = None
        self._log = None

    def start(self, timeout: int = 180) -> tuple[str, DshClient]:
        cmd = [self.dsh_bin, "--profile", self.profile]
        if self.patch:
            cmd += ["--patch", self.patch]
        cmd += ["--no-open", "--port", "0"]
        self._log = open(self.log_path, "wb")
        self.proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=self._log, stdin=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )

        url = None
        t0 = time.time()
        while time.time() - t0 < timeout:
            line = self.proc.stdout.readline()
            if not line:
                if self.proc.poll() is not None:
                    raise DshError(f"dsh web 启动即退出：\n{self._tail_log()}")
                continue
            m = re.search(r"(http://\S+/\?token=\S+)", line)
            if m:
                url = m.group(1)
                break
        if not url:
            raise DshError(f"等待 dsh web 启动超时（{timeout}s）\n{self._tail_log()}")

        base, token = url.split("/?token=", 1)[0], url.split("token=", 1)[1]

        # 用启动令牌换签名 cookie：带令牌访问会 303 + Set-Cookie
        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None

        cookie = None
        try:
            urllib.request.build_opener(_NoRedirect).open(
                urllib.request.Request(f"{base}/?token={token}", headers={"Accept": "*/*"}),
                timeout=60)
        except urllib.error.HTTPError as e:
            cookie = e.headers.get("Set-Cookie")
        if not cookie:
            raise DshError("启动令牌换 cookie 失败（没拿到 Set-Cookie）")
        self.check_activation()
        return base, DshClient(base, cookie)

    #: 加载器报告「某行没激活」时的特征串。措辞来自 `dsh` 自己的启动摘要
    #: （`dsh: warning: N entry/entries did not activate`）。
    _DEACTIVATE_MARK = "did not activate"

    def check_activation(self) -> None:
        """启动后核对没有插件行加载失败——**评测前提被悄悄换掉的唯一哨兵**。

        为什么非查不可：插件行不激活时 dsh 只在 stderr 里留一行警告，进程照常
        起来、问题照常能跑完、Excel 照常出，只有会话事件流里少了几条事件。本仓库
        已经踩过一次：patch 把 `permission` 预设表的 approval 全改成 never，却
        没同步改 `approval` 的 policy，`PermissionPresetService` 构造函数的
        `inferredDefault` 落成保留值 "custom" 直接抛错，**整个 permission 插件
        不激活**。结果 sandbox/mode 与权限预设事件消失、审批超时文案对不上，
        但十二题全部"正常完成"，没有任何一处报错——这种偏差靠看结果永远发现不了，
        只能在这里拦。
        """
        tail = self._tail_log()
        if self._DEACTIVATE_MARK not in tail:
            return
        bad = [ln.strip() for ln in tail.splitlines()
               if self._DEACTIVATE_MARK in ln or "Error:" in ln]
        raise DshError(
            "dsh 启动时有插件行未能激活，评测前提已被改变，拒绝继续：\n  "
            + "\n  ".join(bad[:6])
            + "\n（完整日志：%s）" % self.log_path)

    def _tail_log(self) -> str:
        try:
            if self._log is not None:
                self._log.flush()
            with open(self.log_path, "rb") as f:
                return f.read().decode("utf-8", "replace")[-2000:]
        except OSError:
            return ""

    def stop(self) -> None:
        """收掉 dsh web。**必须整棵树杀**，不能只 terminate 直接子进程。

        踩过的坑：`dsh_bin` 是 `...\\npm\\dsh.cmd`，node 服务是它的**子进程**。
        `proc.terminate()` 只打死 cmd.exe 这个包装器，node 还活着；包装器一死
        `proc.wait()` 立刻返回成功，于是 `except` 里的 `kill_tree()` 兜底永远不执行。
        结果是**每次跑题都漏一个 node dsh 服务**——实测一轮十二题跑完，机器上积了
        28 个（20261013/20261014 几批加起来的），它们各自占着自己的 `_dsh_web.log`
        句柄（删临时目录时报 `Device or resource busy`）、占着端口与内存，还会让
        下一轮的启动时机与资源竞争变得不可复现。
        所以顺序反过来：先按 pid 整棵树杀（`taskkill /T`），再回收句柄。
        """
        if self.proc is not None:
            pid = self.proc.pid
            try:
                kill_tree(pid)
            except Exception:
                pass
            try:
                self.proc.wait(timeout=20)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None
        if self._log is not None:
            try:
                self._log.close()
            except Exception:
                pass
            self._log = None


# ---------------------------------------------------------------------------
# 非交互模式下的「卡在确认」自救
# ---------------------------------------------------------------------------
# agent 人设要求遇到歧义先向用户确认。脚本不是浏览器客户端，阻塞式提问会永久挂起，
# 所以派生 preset 把 ask_user_question 切成 timed 版：窗口一过工具返回 pending，
# 提问变成 continued，脚本就能用 userQuestions/answer 作答（选推荐项），
# agent 继续把活干完。下面这套文本标记是兜底——万一 agent 没用工具、只在正文里问，
# 照样能在同一 session 里补一轮默认答复。
CLARIFY_MARKERS = (
    "请选择", "请选一", "选一", "请确认", "请回复", "请告知", "请指示", "请问",
    "请从以下", "从以下方式中", "需要你确认", "需要你先确认", "是否允许",
    "是否需要我", "需要我继续", "你想怎么", "先确认一下", "确认执行方式",
    "请提供", "选好后", "你选一个", "回复序号", "回复对应编号", "回复编号",
    "确认后我",
    # 「计划确认」闸门：重任务会先建计划、停在界面上等你点确认，正文只回一句回执、
    # 既不提问也不阻塞。只放**足够具体**的整句，不放「分析计划」这种泛词——否则
    # 一份正常长报告只要提到计划就会被误判成「停在确认」。措辞是模型现写的，整句表
    # 必然漏，变体由下面的 CLARIFY_PLAN_RE / CLARIFY_CONFIRM_RE 兜。
    "已为您创建分析计划", "已创建分析计划", "计划已创建", "分析计划已创建",
    "可在界面查看并按需调整", "在界面查看并按需调整", "请到界面确认",
    "确认后开始执行", "如无异议，我将", "确认后我将开始",
)
#: 「有条件**才**需要」的状语。句内出现它 = 这一句是**交付之后**的可选加料邀请，
#: 不是阻塞式提问（见 ``needs_clarification``）。只收明确的「若需/如需…」形态，
#: 不收「若您/如您」——后者可能是真问题的开头。
CONDITIONAL_HINTS = (
    "若需", "如需", "如有需要", "若有需要", "若还需要", "如还需要",
    "需要的话", "必要时", "如果你需要", "如果您需要", "若您需要", "如您需要",
    "后续如需", "后续若",
)


CLARIFY_RE = re.compile(r"(选|回复|输入|键入)\s*[1-9１-９]")

#: 「停在计划确认上」的正则版：整句表要逐字对上，而这类回执是模型现写的。
#: 依据同类 runner 的 CLARIFY_PLAN_RE（历史批次里差一个字就漏过整句表，
#: run 停在计划上收工）。dsh 侧同形事件最常见于
#: ``todo_write`` 之后只回一句「计划已生成/确认后开始执行」。
CLARIFY_PLAN_RE = re.compile(r"(创建|生成|拟定|制定|草拟)[^。！？\n]{0,24}?计划")
CLARIFY_CONFIRM_RE = re.compile(
    r"确认[^。！？\n]{0,12}(后|即|之后)[^。！？\n]{0,12}"
    r"(开始|执行|继续|取数|产出|启动|动手)")

#: 正则那两条只在「正文短得不像作答」时才认（回执一两句 vs 真报告几千字）。
PLAN_GATE_MAX_CHARS = 400

DEFAULT_REPLY = (
    "按你给出的推荐方案（第 1 项）直接执行，不用再向我确认；"
    "如果某项工具调用失败，请重试并换等价参数继续，最终直接给出完整结果。"
)

#: 已知**无害**的工具错误特征。命中的工具调用状态仍是 failed（明细表如实可查），
#: 但不计入「错误信息」——它把整格从「完成」拖成「完成(有告警)」，还会占着那一列
#: 把真正的告警淹掉。
#:
#: ``SetNamedSecurityInfoW ... grantWrite(...)`` 是 DSH 的 pwsh 工具在执行前给工作目录
#: 补 ACL 时报的（Win32 5 = 拒绝访问，目录本来就已经可写），命令本身照跑、结果照回。
#: 20261018 那批 8 格挂着它，满列「完成(有告警)」。
BENIGN_TOOL_ERROR_MARKERS = ("SetNamedSecurityInfoW", "grantWrite(")

#: ``turn/end`` 的 ``reason.kind`` 命中这些值 = 模型被**输出长度上限**截断，
#: 不是「答完了」。2026-10-18 q03（PE 筛选 955 只）就是这么交卷的：正文停在
#: 「先把三段原始数据落盘」，事件流以 ``{"kind":"max-tokens"}`` 收尾，脚本却把它
#: 记成「完成」，最终输出只剩 85 字——评分侧拿到一段半截话。
#: 同一形态在 20261012-124519、20261013-032603 两批的 q03 上也出现过：交付物是
#: 几百上千行的长清单时，撞上限是常态，不是偶发。
TRUNCATION_REASONS = frozenset({
    "max-tokens", "max_tokens", "maxtokens", "max-output-tokens",
    "max_output_tokens", "length", "token-limit", "token_limit", "output-limit",
})

#: 被截断后在同一 session 内投的续写指令。要点是**接着写**：重发一遍同样会再撞
#: 上限，永远写不完；剩余内容仍然很长时，先落盘再在正文给路径与摘要。
CONTINUE_REPLY = (
    "上一轮回答被输出长度上限截断了，正文没写完。请**接着刚才的位置继续写**，"
    "不要重发已经写完的部分，直接输出剩余内容；如果剩余内容仍然很长，"
    "请先把完整结果落盘成文件，再在正文里给出文件路径和关键结论摘要。"
)

#: 子 Agent 已派发但未收口时的**静默**上限（秒）：父会话事件流静默到这个数，就
#: 判定子 Agent 不会回灌了，改让模型自己收口（见 ⓪b 与 ②-1）。
#:
#: 为什么是「静默」而不是「总时长」：父会话事件流里本来就有子 Agent 的活动——
#: 20261018-150222 的 q04 一共 361 条事件，子 Agent 干活时流是动的。反过来
#: 20261018-214325 的 q04，派完子 Agent 后**一条事件都没有**、静默 33 分钟，
#: 那不是「在写」，是根本没回灌。
#:
#: 2026-10-18 二次修正：先前的做法是「未收口就整段豁免空转闸、一路等到预算尾」，
#: 依据是「宽限期一到就开火会掐掉正在写子 Agent 的会话」。实测证明那个诊断是错的
#: ——同一批里被判「空转无进展」的 q04，静默前 341 秒同样一条事件都没有。整段豁免
#: 的代价是：白烧 39 分钟（2355s）才收工，状态还记成「超时」，而实情是「不干了还等」。
SUBAGENT_GRACE = 900.0

#: 「一步已起步、还没走完」的事件类型（见 run_query 的 ⓪b 空转闸）。
#: ``step/start`` = 模型在生成；``tool/call`` = 工具还没回结果；
#: ``assistant/message`` = 这一步已出一段正文、还没 step/end。这三种之后
#: 事件流静默是**预期行为**（dsh 的 stdout 不流式），不是在挂死。
INFLIGHT_EVENT_TYPES = ("step/start", "assistant/message", "tool/call")


def _step_open(evs: list[dict]) -> bool:
    """最后一个 ``step/start`` 是否还没有配对的 ``step/end``（= 有一步没走完）。

    只判「末尾事件类型」会漏：``step/start`` 之后常有**非在途**事件插队——
    ``user/message`` 把后台任务的回灌贴进来、``agent/inbox/spliced`` 补一轮排队——
    末尾类型一落到它们身上，60 秒闸就重新生效，把**正在生成的模型**切停。
    20261027-190625 的 DSH q38 就是这么丢的：step 10 已 ``step/start``，紧跟着一条
    后台 pwsh 的 ``user/message``，静默 60 秒即被判「空转无进展」，而它正要落 DOCX
    （``02_artifacts/DSH/q38/files/report/`` 已经建好）。dsh 的 stdout 不流式，
    生成阶段本来就一个事件都不落，这一段的静默是预期行为，归 ``--inflight-stall`` 管。
    """
    for ev in reversed((evs or ())[-200:]):
        t = str(ev.get("type") or "")
        if t == "step/end":
            return False
        if t == "step/start":
            return True
    return False

#: 「一步已起步、还没走完」期间允许的最长静默（秒）。与另三个 runner 的
#: ``--inflight-stall`` 同一口径：60 秒闸只用来抓「什么都没有」的空转。
#: 依据（20261027 批实测）：q01 的 ``step/start`` 之后整整 60 秒才有下一条事件、
#: q12/q22 同样卡在 60s 上——而同一批里那 9 格「空转无进展」有 4 格正是这一形态
#: 被切掉的；DeepSeek-V4.1-Flash 单步生成 40~90 秒属常态。
INFLIGHT_STALL_SECONDS = 600

#: 子 Agent 不回灌时最多救几次。只救一次：收口指令投出去模型都没反应，再投一条
#: 一模一样的话术只是把同样的等待再来一遍——那时正确的结果是如实记「空转无进展」，
#: 而不是接着烧预算。
MAX_SUBAGENT_RECOVERIES = 1

#: 子 Agent 长时间不回灌时投给模型的**收口指令**：别等了，自己把结果写完。
SUBAGENT_RECOVERY_REPLY = (
    "你派出的子 Agent 长时间没有回灌任何结果，不要再等它们了：请用你已经拿到的数据，"
    "缺的部分自己补调工具取一次，然后直接输出最终结果；确实取不到的部分，"
    "在正文里如实标注缺口，不要停在「等待子 Agent」上。"
)


def subagent_catalog_size(proj: dict | None) -> int:
    """projections 里已派发的子 Agent 个数（两种形状：list / ``{head:{values}}``）。"""
    if not isinstance(proj, dict):
        return 0
    cat = proj.get("subagentCatalog") or []
    if isinstance(cat, list):
        return len(cat)
    return len(((cat.get("head") or {}).get("values") or []))


def subagents_unsettled(proj: dict | None) -> bool:
    """派发了子 Agent、但它们还没收口（``subagentTiming.settledMs`` 为 0/缺省）。"""
    if not subagent_catalog_size(proj):
        return False
    return not (proj.get("subagentTiming") or {}).get("settledMs")


def last_turn_end_reason(events: list[dict]) -> str:
    """最后一次 ``turn/end`` 的 ``reason.kind``（取不到给空串）。

    dsh 正常收尾写 ``{"kind":"completed"}``；被输出长度上限掐断写
    ``{"kind":"max-tokens"}``。别的路径可能只给字符串，一并兼容。
    """
    reason = ""
    for ev in events:
        if ev.get("type") != "turn/end":
            continue
        r = (ev.get("data") or {}).get("reason")
        if isinstance(r, dict):
            reason = str(r.get("kind") or r.get("type") or r.get("reason") or "")
        elif r:
            reason = str(r)
    return reason.strip().lower()


def turn_truncated(events: list[dict]) -> bool:
    """会话是否以「被输出长度上限截断」收尾（见 ``TRUNCATION_REASONS``）。"""
    return last_turn_end_reason(events) in TRUNCATION_REASONS


def needs_clarification(text: str) -> bool:
    """最终输出是否停在「等你确认」上。

    非交互模式下 agent 停在澄清提问 = 这题没跑完，需要同会话续答。

    **2026-10-18 改：按句判，并放过「答完之后的可选邀请」。** 原实现是整段扫关键词
    ——结尾 3000 字里只要有「请提供」就判「停在确认」。可那一句常常是交付**之后**的
    加料邀请：「若需补全变动率…请提供标的与报告期」。DSH q06 就是这么被误判的：一轮
    就把 Markdown 表格交出来了，却因为这句话被连补两轮默认答复（模型还得反过来纠正
    脚本"我没给过推荐方案"），最后把一格**已完成**的作答记成「未完成(停在确认)」。

    判据现在收成两条：
      ① 命中提示词的那**一句**里没有「若需/如需…」这类条件状语；
      ② 这一格**还没东西可评**（正文短于 ``MIN_SUBSTANTIVE_CHARS``）才按阻塞式提问
         处理——真在等输入的那种提问，正文里本来就只有那个问题。
    """
    if not text:
        return False
    for sent in re.split(r"[。；;！!？?\n]", text[-3000:]):
        s = sent.strip()
        if not s:
            continue
        if not (any(m in s for m in CLARIFY_MARKERS) or CLARIFY_RE.search(s)):
            continue
        if any(h in s for h in CONDITIONAL_HINTS) and len(text) >= MIN_SUBSTANTIVE_CHARS:
            continue          # 有条件才需要 = 可选邀请；正文已能成篇，不算「没答完」
        return True
    # 计划确认闸门（正则版）：正文短得不像作答、又带「创建…计划 / 确认后…开始」
    # 的措辞 → 按「停在确认」处理，同会话续一轮默认答复。
    if len(text.strip()) <= PLAN_GATE_MAX_CHARS:
        t = text[-3000:]
        if CLARIFY_PLAN_RE.search(t) or CLARIFY_CONFIRM_RE.search(t):
            return True
    return False


def pick_answer(questions: list[dict], reply: str) -> dict:
    """把 ask_user_question 的题目转成结构化答复：优先选带「推荐/Recommended」的项。"""
    answers = []
    for q in questions:
        opts = q.get("options") or []
        chosen = ""
        for o in opts:
            label = str(o.get("label") or "")
            if "recommended" in label.lower() or "推荐" in label:
                chosen = label
                break
        if not chosen and opts:
            chosen = str(opts[0].get("label") or "")
        item: dict = {"id": q.get("id") or "", "selected": [chosen] if chosen else []}
        if not chosen:
            item["custom"] = reply       # 纯开放式提问，直接给默认答复
        answers.append(item)
    return {"answers": answers}


def answer_continued(client: DshClient, session_id: str, question: dict, reply: str) -> None:
    """对一条 continued 提问作答（答复会作为 user message 注入同一 session）。"""
    batch = pick_answer(question.get("questions") or [], reply)
    client.answer_question(session_id, question["callId"], batch)


# ---------------------------------------------------------------------------
# 跑单题
# ---------------------------------------------------------------------------
def run_query(client: DshClient, idx: int, question: str, *,
              preset: str, timeout: int, poll: int, run_dir: str,
              max_followups: int = 2, reply: str | None = None,
              continue_reply: str | None = None,
              subagent_reply: str | None = None,
              max_subagent_recoveries: int = MAX_SUBAGENT_RECOVERIES,
              open_stall: int = 300, idle_stall: int = 0,
              inflight_stall: int = INFLIGHT_STALL_SECONDS,
              approval_stall: int = 90) -> dict:
    """跑一道题，返回原始记录。

    每题一个独立 session；首轮 session/prompt 起对话。之后两类澄清都会在同一
    session 内自动续答，最多 max_followups 轮：

      ⓪ 阻塞式澄清：提问长时间停在 state=="open"（模型传了 timeout=-1，工具走
         阻塞路径）→ 无法作答，超过 open_stall 秒放弃等待，状态记「澄清挂起」
      ⓪b 空转：会话事件流静默超过 idle_stall 秒（0=关闭）→ 不再等，按现状收工，
         状态记「空转无进展」。投出答复、或处在子 Agent 宽限期内都算「有动静」
      ① 工具式澄清：projections.userQuestions.active 里 state=="continued" 的提问
         → userQuestions/answer（选推荐项）
      ② 文本式澄清：最终输出命中 CLARIFY_MARKERS/CLARIFY_RE
         → 再发一次 session/prompt（默认答复）
      ③ 输出被截断：本轮 turn 正常 end，但 ``reason.kind == max-tokens``——模型
         是「写到一半被掐断」，不是「答完了」→ 同一 session 内投续写指令
    """
    qid = f"q{idx:02d}"
    workdir = os.path.join(run_dir, qid)
    os.makedirs(workdir, exist_ok=True)

    events_path = os.path.join(run_dir, f"{qid}.jsonl")
    meta_path = os.path.join(run_dir, f"{qid}.meta.json")

    print(f"\n{'=' * 78}\n[{qid}] {question.splitlines()[0][:60]}...")
    print(f"[{qid}] workdir={workdir}  preset={preset}")

    started = datetime.now().astimezone()
    t0 = time.time()
    rounds = 0
    timed_out = False
    stalled = False
    idle_stalled = False         # 事件流静默切停（见 ⓪b）
    approval_stalled = False     # 审批请求无人应答（见 ⓪a）
    approach_since = 0.0         # 审批请求首次出现的时刻（见 ⓪a）
    last_activity = t0           # 最后一次「有动静」的时刻：新事件落进事件流
    spawn_error = None
    session_id = None
    turn_ends = 0
    turn_ends_at_answer = 0
    events: list[dict] = []
    written = 0
    all_projections: dict = {}
    followups = 0
    answered_calls: set[str] = set()   # 已投过答复的提问 callId（答复要排队，见 ①）
    last_answer_at = 0.0
    #: 我方最后一次往会话里投话（首问 / 答复 / 续写 / 收口）的时刻。投完到模型
    #: 落下第一条新事件之间的静默，是**在途生成**，不是挂起：dsh 的事件流不流式，
    #: 新的一步起步前一条事件都不落。丢了它就会拿 60 秒闸去切刚被叫起来的模型。
    #: 收到任何新事件即清零（见主循环的 grew 分支）。
    await_since = 0.0
    open_since = 0.0                   # 提问连续处于 open 的起始时刻（见 ⓪）
    clarify_since = 0.0                # 提问「挂着待答」的起始时刻（open + continued，见 ⓪）
    subagent_recovered = False         # 子 Agent 不回灌 → 改让模型自行收口（见 ⓪b）
    sub_wait_noted = False             # 「等子 Agent 成稿」是否已提示过（见 ②-1）
    subagent_recoveries = 0            # 已投过几次收口指令（见 ⓪b）
    truncated_seen = False             # 出现过「被输出长度上限截断」（见 ③）
    truncated_unrecovered = False      # 续写轮次用尽后仍被截断

    try:
        session_id = client.create_session(workdir, preset)
        print(f"[{qid}] session={session_id}")
        client.prompt(session_id, question)
        rounds = 1
        await_since = time.time()
    except DshError as exc:
        spawn_error = str(exc)
        print(f"[{qid}] ✗ {spawn_error}")

    fout = open(events_path, "w", encoding="utf-8", newline="\n")
    try:
        while session_id and not timed_out:
            if timeout and time.time() - t0 > timeout:
                timed_out = True
                print(f"[{qid}] ⏱ 超时（{timeout}s）")
                break

            time.sleep(poll)
            try:
                evs = client.events(session_id)
                proj = client.projections(session_id)
            except DshError as exc:
                print(f"[{qid}] 轮询失败：{exc}")
                continue

            all_projections = proj
            events = evs
            grew = len(evs) > written
            for ev in evs[written:]:
                fout.write(json.dumps(ev, ensure_ascii=False) + "\n")
            written = len(evs)
            if grew:
                last_activity = time.time()      # 事件流又动了，空转计时归零（见 ⓪b）
                await_since = 0.0                # 模型落了新事件 = 新一轮已在途

            turn_ends = sum(1 for e in evs if e.get("type") == "turn/end")

            # ⓪ 阻塞式澄清看门狗
            #    timed schema 允许模型给 ask_user_question 传 `timeout`，而 -1 会让
            #    工具走 `ask()` 阻塞路径（dsh-tool-ask-user/lib/index.js: `if (timeout
            #    !== -1)` 才走 askTimed）——没有 UI provider 时永久等待。这种提问在
            #    projections 里是 state=="open"（工具尚未返回），而 userQuestions/answer
            #    只认 "continued"（`this.continued(agent).find(...)`，查不到就 return
            #    false），脚本无法替它作答。只能限时放弃，别白等整个 --timeout。
            uq = proj.get("userQuestions") or {}
            active = uq.get("active") or []
            open_q = [q for q in active if q.get("state") == "open"]
            # 「待答中」要连 continued 一起算：工具窗口一到就从 open 翻成 continued，
            # 而**事件流此刻还没动**——只认 open 的话，计时会在这一瞬间清零，⓪b 的
            # 空转闸随即拿着此前累计的静默（实测 119s）把整格切停。同一条提问的
            # 两个阶段必须共用同一个起点。
            pending_q = [q for q in active
                         if q.get("state") in ("open", "continued")
                         and str(q.get("callId")) not in answered_calls]
            if pending_q:
                if not clarify_since:
                    clarify_since = time.time()
            else:
                clarify_since = 0.0
            if open_q:
                if not open_since:
                    open_since = time.time()
                    print(f"[{qid}] 澄清提问处于 open（工具阻塞中，模型可能传了 timeout=-1）")
                elif open_stall and time.time() - open_since >= open_stall:
                    stalled = True
                    print(f"[{qid}] ⏱ 提问已 open {open_stall}s 无进展 → 放弃等待"
                          f"（-1 阻塞路径，脚本无法作答）")
                    break
            else:
                open_since = 0.0
            if clarify_since and not open_q and open_stall \
                    and time.time() - clarify_since >= open_stall:
                # 工具窗口到了、却一直没人把它接下去（连续答轮次用尽等）→ 同样按
                # --open-stall 放弃。盖子必须留着，否则放宽 ⓪b 就变成无限等。
                stalled = True
                print(f"[{qid}] ⏱ 澄清提问已挂起 {open_stall}s 仍未接续 → 放弃等待")
                break

            # ⓪a 审批无应答看门狗：模型申请沙箱提权（`sandbox_permissions`），
            #     `dsh-user-approval` 派发 `approval/request` waterfall 等人答复，
            #     而这条线在 web profile 里只有 UI 面板在接（宿主只装了
            #     `dsh-client-ui-approval`，面板不做拦截，无人应答时 waterfall 会
            #     一直排队），脚本更没订阅 `$events` 流。于是事件流在
            #     `approval/asked` 之后彻底静默，只能等 ⓪b 的空转看门狗兜底，
            #     诊断信息里还被写成泛泛的「无进展」。
            #     20261014 q04/q09 就是这么废掉的：两个平台 90 秒交卷，DSH 挂到
            #     300s 被切停，输出区为空。
            #     这里只负责**识别并说清原因**，真正让模型不申请提权的是
            #     `--approval-mode deny`（patch 把预设表改成 approval: never）。
            if any(e.get("type") == "approval/asked" for e in evs):
                approach_since = approach_since or time.time()
                if time.time() - approach_since >= approval_stall:
                    approval_stalled = True
                    print(f"[{qid}] ⏱ 审批请求已挂起 {time.time() - approach_since:.0f}s "
                          f"（≥{approval_stall}s）无人应答 → 按现状收工"
                          f"（模型申请了 sandbox_permissions 提权，"
                          f"无 UI 环境下无人能批；建议 --approval-mode deny）")
                    break

            # ⓪b 空转看门狗：与澄清状态无关，只看「事件流还有没有在动」
            #     ⓪ 要求提问**连续**处于 open，可一旦脚本把答复投出去，open 就变成
            #     continued 并消失，⓪ 从此够不着；而会话若不再产出事件，② 的收尾判据
            #     （要再看一次 turn/end）永远不成立，只能干等到 --timeout。实测代价：
            #     20261010 q03 最后一条事件落在 217s，脚本却跑满 1800s，同一道题另外
            #     两个平台 90 秒内就交了卷——三个平台的作答窗口差到 20 倍，没法比。
            #     静默时长从「最后一次动静」起算：新事件、或刚投出答复都算动静。
            #     子 Agent 未收口时**不豁免、只抬高阈值**（``SUBAGENT_GRACE``）：静默
            #     本身就是有效的活性信号（见 SUBAGENT_GRACE 的实测记录）。静默到阈值
            #     还有续答额度，就投一条「别等子 Agent 了，自己收口」；额度用尽才按
            #     现状收工。
            quiet_for = time.time() - max(last_activity, last_answer_at)
            _unsettled = subagents_unsettled(proj)
            _idle_limit = max(idle_stall, SUBAGENT_GRACE) if _unsettled else idle_stall
            # 「一步已起步、还没走完」也抬阈值（见 INFLIGHT_EVENT_TYPES）。dsh 的
            # 事件流不流式，生成阶段本来一个事件都不落；60 秒闸套在这一段上，切掉
            # 的是**正在生成的模型**而不是挂死的会话——20261027 批 DSH 那 9 格
            # 「空转无进展」里 q01/q03/q12/q22 就是这么废的（q01 甚至是在脚本
            # 自动答完澄清提问之后的下一步生成里被切掉的）。真挂死的
            # ``ask_user_question``（模型传 timeout=-1）仍由 ⓪ 的 --open-stall 收口，
            # 它比这道闸先到，诊断也更准。
            _last_type = str(evs[-1].get("type") or "") if evs else ""
            if _last_type in INFLIGHT_EVENT_TYPES or _step_open(evs) or await_since:
                # 「最后一条是在途事件」或「我方刚投过话、模型还没落新事件」都算在途：
                # 后者修的是 q03 那类——脚本自动补答一轮之后，模型要 40~90 秒才起
                # 新的一步，而此时最后一条事件仍是上一轮的 turn/end，会拿 60 秒闸切停。
                _idle_limit = max(_idle_limit, inflight_stall or _idle_limit)
            if clarify_since:
                # 澄清提问挂着时**不吃 idle_stall 那道闸**。模型给 ask_user_question
                # 传的是一个**正整数窗口**（实测 60 / 90 / 120 / 180 秒），窗口一到
                # 工具自己回 ``{pending:true}``，① 的自动续答立刻把它接上——这一段
                # 静默是**预期行为**，不是挂起。把 60 秒闸套在这里会抢跑并整格打掉：
                # 20261027 那批 q08/q12/q22/q24/q25/q28/q29 就是这么废的（q25 请求
                # 120 秒、61 秒被切停；同一批 q07/q16 请求 60 秒，抢在闸前回到，
                # 反而跑完了——同一份代码两种结局，差别只在窗口长度）。
                # 这个状态本来就归 ⓪ 的 ``--open-stall`` 看门狗管，这里抬到同一口径：
                # 真阻塞（模型传 timeout=-1）仍由 ⓪ 收口，而且状态更准
                # （「澄清挂起」而不是泛泛的「无进展」）。
                _idle_limit = max(_idle_limit, open_stall or _idle_limit)
            if idle_stall and quiet_for >= _idle_limit:
                # 注意：这里**不**看 ``followups``（澄清续答的额度）。两件事互不相干——
                # 20261018-214325 的 q08 就是被共用额度坑掉的：模型先问了 2 次澄清，
                # 额度用尽，轮到大模型派的 2 个子 Agent 静默时不剩一次自救机会，只能
                # 判「空转无进展」（那一格其实已经写了 3510 字）。自救次数由
                # ``MAX_SUBAGENT_RECOVERIES`` 单独封顶。
                if _unsettled and subagent_recoveries < max_subagent_recoveries:
                    print(f"[{qid}] ⏱ 子 Agent 未回灌（静默 {quiet_for:.0f}s"
                          f" ≥{_idle_limit:.0f}s）→ 不再干等，投递收口指令"
                          f"（第 {rounds + 1} 轮）")
                    try:
                        client.prompt(session_id,
                                      subagent_reply or SUBAGENT_RECOVERY_REPLY)
                        rounds += 1
                        turn_ends_at_answer = turn_ends
                        last_answer_at = time.time()
                        last_activity = time.time()
                        await_since = time.time()
                        subagent_recovered = True
                        subagent_recoveries += 1
                        # rounds 记这一轮；followups 不动——澄清的额度留还给澄清。
                        continue
                    except DshError as exc:
                        print(f"[{qid}] 收口指令投递失败：{exc}")
                idle_stalled = True
                print(f"[{qid}] ⏱ 事件流静默 {quiet_for:.0f}s（≥{_idle_limit:.0f}s）"
                      f"且无排队澄清 → 判无进展，按现状收工")
                break

            # ① 工具式澄清 → 结构化作答
            #    timed 版 ask_user_question 超时后工具返回 {pending:true}，该提问在
            #    projections 里变成 state=="continued"，可以远程作答；答复会作为
            #    user message 注入同一个 session，agent 继续干活。
            #
            #    注意：答复是**先排队、等 agent 收下才落库**的，所以投出去之后
            #    提问在 projections 里还会是 continued 一小会儿（实测）。必须用
            #    answered_calls 去重，否则会对同一条提问反复投递，第二次直接报
            #    "a reply is already queued for this question"，白白吃掉续答轮次。
            continued = [q for q in active if q.get("state") == "continued"]
            fresh = [q for q in continued if str(q.get("callId")) not in answered_calls]
            if fresh and followups < max_followups:
                q = fresh[0]
                print(f"[{qid}] 检测到澄清提问（{str(q.get('callId'))[:18]}…）"
                      f"→ 自动作答（第 {followups + 1} 轮）")
                answered_calls.add(str(q.get("callId")))   # 先登记，避免下一轮重复投
                try:
                    answer_continued(client, session_id, q, reply or DEFAULT_REPLY)
                    followups += 1
                    rounds += 1
                    turn_ends_at_answer = turn_ends
                    last_answer_at = time.time()
                    await_since = time.time()
                except DshError as exc:
                    if "already queued" in str(exc):
                        print(f"[{qid}] 该提问已排上答复，跳过重复投递")
                    else:
                        print(f"[{qid}] 作答失败：{exc}")
                continue

            # ①b 输出被截断 → 接着写（放在收尾判定之前：截断时「没写完」比
            #     「停在确认」更贴近实情，先续写、下一轮再判澄清）。判据必须看
            #     **本轮**的 turn/end（turn_ends > turn_ends_at_answer），否则上一次
            #     的截断原因会一直背到后面几轮，把正常收尾也当截断。
            if turn_ends > turn_ends_at_answer and turn_truncated(events):
                truncated_seen = True
                if followups < max_followups:
                    print(f"[{qid}] 上一轮被输出长度上限截断"
                          f"（turn/end reason=max-tokens）→ 同一 session 内续写"
                          f"（第 {followups + 1} 轮）")
                    try:
                        client.prompt(session_id, continue_reply or CONTINUE_REPLY)
                        followups += 1
                        rounds += 1
                        turn_ends_at_answer = turn_ends
                        last_answer_at = time.time()
                        await_since = time.time()
                        continue
                    except DshError as exc:
                        print(f"[{qid}] 续写失败：{exc}")
                else:
                    truncated_unrecovered = True

            # ② 收尾判定：本轮 turn 已结束、且没有排队消息
            #    （agent 正忙时 inbox 也可能为空，所以必须配合 turn/end 一起看）
            inbox = proj.get("inbox") or {}
            if turn_ends > 0 and not (inbox.get("next-turn") or inbox.get("next-step")):
                # ②-1 子 Agent 未收口就不能收工
                #      父会话派完子 Agent 会发一条「已派发，正在取数」的话术，此时
                #      turn 正常 end，但真正成稿在子 Agent 回灌之后的**下一轮**。
                #      判据是 projections.subagentTiming.settledMs：0/缺省 = 未收口。
                #      q08 没有这道闸，快照就停在派发那一刻，丢掉 4 次调用和真正的答案
                #      （最终输出只剩 81 字的「正在取数中」）。
                if subagents_unsettled(proj):
                    # 子 Agent 未收口 → 不收工；但**不干等**：多久没动静由 ⓪b 的
                    # 静默阈值裁决（超过 SUBAGENT_GRACE 就改让模型自己收口）。
                    if not sub_wait_noted:
                        sub_wait_noted = True
                        print(f"[{qid}] 已派发 {subagent_catalog_size(proj)} 个子 Agent "
                              f"且未收口 → 继续等待成稿"
                              f"（静默超过 {SUBAGENT_GRACE:.0f}s 则改为让模型自行收口）")
                    continue
                # ②a 文本式澄清兜底：agent 没用工具、只在正文里提问。
                #     刚投过答复时留一段冷静期，等 agent 把答复收下去再判，免得
                #     把「答复还没被收下」误判成「又在提问」而重复补答。
                # 「刚投过话、还没收到任何新事件」（await_since 非空）时不算 settled：
                # 此时最后的正文**就是**上一轮那句提问，再补一次只是把同一句答复重投一遍，
                # 白吃一轮 followup 额度，还要模型反过来纠正「我没给过推荐方案」。
                settled = (time.time() - last_answer_at >= 2 * poll
                           and not await_since)
                if (settled and followups < max_followups
                        and needs_clarification(last_assistant_text(events))):
                    print(f"[{qid}] 最终输出仍是澄清提问 → 同一 session 内补答"
                          f"（第 {followups + 1} 轮）")
                    try:
                        client.prompt(session_id, reply or DEFAULT_REPLY)
                        followups += 1
                        rounds += 1
                        turn_ends_at_answer = turn_ends
                        last_answer_at = time.time()
                        await_since = time.time()
                    except DshError as exc:
                        print(f"[{qid}] 补答失败：{exc}")
                    continue
                # ②b 作答之后必须再看到一次 turn/end 才算跑完
                if turn_ends > turn_ends_at_answer:
                    break
    finally:
        fout.close()

    elapsed = time.time() - t0
    ended = datetime.now().astimezone()
    print(f"[{qid}] 耗时={elapsed:.1f}s 轮次={rounds} 事件={len(events)}"
          + ("  (超时终止)" if timed_out else "")
          + ("  (澄清挂起终止)" if stalled else "")
          + ("  (审批挂起终止)" if approval_stalled else "")
          + ("  (空转终止)" if idle_stalled else "")
          + ("  (输出被截断)" if truncated_unrecovered else ""))

    # 实跑模型在这里就取出来：`build_row` 那边是从 `classify_events` 的返回里拿，
    # 而 meta.json 是本函数自己写的，两条路都得落到同一个信源上。
    model, models = observed_model(events)

    with open(meta_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump({
            "qid": qid, "sessionId": session_id, "question": question,
            "started": started.isoformat(), "ended": ended.isoformat(),
            "elapsed": round(elapsed, 2), "rounds": rounds, "timedOut": timed_out,
            "stalled": stalled, "idleStalled": idle_stalled,
            "truncated": truncated_seen,
            "truncatedUnrecovered": truncated_unrecovered,
            "subagentRecovered": subagent_recovered,
            "spawnError": spawn_error, "eventCount": len(events),
            # 实跑模型。dsh 的 projections 里没有模型字段，所以要在这里单独落盘，
            # 否则 `runlog.read_run_meta()` 读不到、下游只能拿配置声明值兜底。
            "model": model, "models": models,
            "projections": all_projections,
        }, f, ensure_ascii=False, indent=1)

    return {
        "qid": qid, "idx": idx, "question": question, "workdir": workdir,
        "events_path": events_path, "meta_path": meta_path,
        "started": started, "ended": ended, "elapsed": elapsed,
        "timed_out": timed_out, "stalled": stalled, "idle_stalled": idle_stalled,
        "truncated": truncated_seen,
        "truncated_unrecovered": truncated_unrecovered,
        "subagent_recovered": subagent_recovered,
        "spawn_error": spawn_error, "t0": t0,
        "session_id": session_id, "rounds": rounds,
        "projections": all_projections,
    }


# ---------------------------------------------------------------------------
# 瞬时故障重试
# ---------------------------------------------------------------------------
#: 单题最大尝试次数：1 次原始 + 2 次重试。
MAX_ATTEMPTS = 3

#: 判定「实质回答」的字符下限。低于此值视为没有作答。
MIN_SUBSTANTIVE_CHARS = 200

#: 基础设施瞬时故障的特征串。**只在命中时重试**，宁可漏重试也不要把 harness
#: 的真实失败重跑掉。三份跑批脚本共用同一份名单，保证三平台对称。
TRANSIENT_MARKERS = (
    # 网关实测原话（限流 / 额度）
    "请稍等片刻后再试", "额度校验失败", "请稍后重试",
    # 网关上游整段拒绝（2026-10-12 实测）：SSE 里回一个 error 事件，
    # 文本是「消息发送失败，请刷新页面后重试」，code=INVALID_REQUEST /
    # status_code=404，assistant content 为空、token 全 0。这在语义上是**基础设施
    # 瞬时故障**（同一请求重发会成功），不是 harness 真的答错了，所以重试。
    # `invalid_request` 一并收进来：它是同一条错误在 `openclawError.kind` /
    # `errorKind` 上的写法，网关换一层包装也是同一件事。
    # 该条只有部分 runner 用得上，但各份名单按「同一份」维护，故同文写入。
    # 2026-10-14 补充：同一条故障换了个**外层话术**——`chat` 事件的
    # `errorMessage` 变成「AI服务调用失败」，`agent` 事件的
    # `data.error` 也是这一句，`openclawError` 里只有同一句话、不带 `kind`。
    # 旧名单只认「消息发送失败」，于是 q09 那次 chat 级 error 一次都没命中，
    # 没有重试，直接按失败收尾（输出区为空、thinking 11 万字全废）。
    # 判据落在文本上太脆，所以两个写法都收：网关换文案不该等于评测换结论。
    "消息发送失败", "AI服务调用失败", "invalid_request",
    # 限流 / 服务端 5xx
    "rate limit", "too many requests", "429", "502", "503", "504",
    # 连接层
    "connection refused", "connection reset", "connection aborted",
    "socket hang up", "econnrefused", "econnreset", "etimedout",
    "网络连接", "网络错误", "服务不可用",
    # 本地服务启动失败（dsh web 端口占用或起不来）
    "启动超时", "启动即退出", "eaddrinuse", "address already in use",
)

#: 网关**拒收请求体**（配置/协议不兼容）类特征。与 TRANSIENT_MARKERS 的区别：
#: 这类错误发生在请求层面，轮次根本没跑起来，跟"这题答成什么样"无关，所以
#: 即使事件流里已经有过渡性文本也算没跑完，重试安全。
#: 2026-10-14 实测：Codex 那条 `400 [invalid_params] json: unknown field "summary"`
#: 题题逐字相同，而旧名单里一个都命不中，于是**一次都没重试**，静默记成"异常退出"。
#: 本条只有 Codex 用得上，但三份名单按「同一份」维护，故同文写入——万一哪天
#: 另两家的网关也换了协议，至少会重试并最终显形，而不是静默零重试。
CONFIG_REJECT_MARKERS = (
    "unknown field", "invalid_params", "unexpected argument",
    # 网关拒收含工具结果的请求体（实测只出现在 Claude Code 那条链上，见
    # runners/claude_trace_eval.py 同名名单里的实测记录）。三份名单按「同一份」
    # 维护，故同文写入；对这三个平台不会命中。
    "messages: unexpected role",
)


def _rec_info(rec: dict) -> dict:
    """重读事件流并结构化——重试判定与 build_row 各自解析一次，互不干扰。"""
    events = read_events_file(rec["events_path"])
    return classify_events(events, rec.get("projections") or {})


def terminal_error(rec: dict) -> str | None:
    """一次运行是否以**错误态**终止；是则返回错误文本（可能为空串），否则 None。

    dsh 的取数工具报错属于 harness 的真实行为，不算故障——所以这里只看
    **启动失败**（dsh web 起不来 / 端口被占），那才是基础设施问题。
    轮询期间断流由 run_query 内部 `continue` 自愈，不需要重试。
    """
    return rec.get("spawn_error") or None


def answer_chars(rec: dict) -> int:
    """本次运行最终回答的字符数。"""
    return len(last_assistant_text(read_events_file(rec["events_path"])) or "")


def _dead_session(rec: dict) -> bool:
    """整轮一次工具调用、一段正文都没有：会话压根没起来，不是「模型在想」。

    空转有两种：模型在想（事件流不流式，见 INFLIGHT_STALL_SECONDS）与会话压根
    没起来。前者重跑只是把成本翻倍；后者重跑是**换一次抽签**——网关偶发不响应、
    或辅助调用（``session/title-llm-request``）挂住时，同一个 session 已经废了，
    新建 session 是唯一的出路。判据因此卡「有没有产出」，不卡「静默了多久」。
    """
    try:
        info = classify_events(read_events_file(rec.get("events_path") or ""),
                              rec.get("projections") or {})
    except Exception:
        return False
    return not info.get("tool_calls") and not info.get("final_output")


def transient_failure(rec: dict) -> str | None:
    """这次运行是否因**基础设施瞬时故障**作废。是则返回原因串，否则 None。

    四个条件同时成立才重试：

    1. 没有实质回答——有答案的运行即使尾部报错也不重跑，重跑只会把证据抹掉；
       例外是 `CONFIG_REJECT_MARKERS`（网关拒收请求体）：这类错误轮次根本没跑
       起来，已有文本只是过渡产物，重试安全；
    2. 不是超时——超时是 harness 真实的性能表现，重跑一次 1800 秒只是把成本
       翻倍，还会掩盖一个应当如实记录的结果；
    3. 以错误态终止；
    4. 错误文本命中 `TRANSIENT_MARKERS` 或 `CONFIG_REJECT_MARKERS`。

    不满足第 4 条的错误**不重试**，由调用方打印出来，不会被静默吞掉。
    """
    if rec.get("timed_out"):
        return None
    if rec.get("idle_stalled"):
        # 空转分两种，见 _dead_session：会话没起来 → 重跑是换一次抽签；模型在想
        # → 重跑只是把成本翻倍，如实记录。
        return ("会话未产出任何内容就被静默闸切停"
                if _dead_session(rec) else None)
    err = terminal_error(rec)
    if err is None:
        return None
    low = err.lower()
    if any(m.lower() in low for m in CONFIG_REJECT_MARKERS):
        return err
    if answer_chars(rec) >= MIN_SUBSTANTIVE_CHARS:
        return None
    if not err:
        return "基础设施返回 error 但未附详情"
    if any(m.lower() in low for m in TRANSIENT_MARKERS):
        return err
    return None


def archive_attempt(run_dir: str, idx: int, attempt: int) -> None:
    """把失败尝试的原始流改名留档，免得重跑把它覆盖掉。"""
    qid = f"q{idx:02d}"
    for ext in (".jsonl", ".meta.json"):
        src = os.path.join(run_dir, f"{qid}{ext}")
        if os.path.exists(src):
            try:
                os.replace(src, os.path.join(run_dir, f"{qid}.attempt{attempt}{ext}"))
            except OSError as exc:
                print(f"[{qid}] ! 留档失败尝试 {attempt} 时出错：{exc}")


# ---------------------------------------------------------------------------
# 事件流解析
# ---------------------------------------------------------------------------
def content_text(content) -> str:
    """把 dsh 的 content 块列表拼成纯文本。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    out: list[str] = []
    for b in content:
        if isinstance(b, dict):
            t = b.get("text")
            if t:
                out.append(str(t))
        elif isinstance(b, str):
            out.append(b)
    return "\n".join(out)


def last_assistant_text(events: list[dict]) -> str:
    """最后一条 assistant 正文（不含 reasoning / tool-call 块）。"""
    text = ""
    for ev in events:
        if ev.get("type") != "assistant/message":
            continue
        msg = (ev.get("data") or {}).get("message") or {}
        if msg.get("role") not in (None, "assistant"):
            continue
        parts = [str(b.get("text")) for b in (msg.get("content") or [])
                 if isinstance(b, dict) and b.get("type") == "text" and b.get("text")]
        if parts:
            text = "\n".join(parts)
    return text


def observed_model(events: list[dict]) -> tuple[str, list[str]]:
    """本次实际跑在哪个模型上——从**请求头事件**取，取不到就留空。

    信源是 dsh 每次向 LLM 发请求时写下的 ``request/header``：它的
    ``data.header.config`` 带 ``provider`` 与 ``model``，是后端自己报的
    路由结果。``request/context`` 的 ``data.model`` 是同一件事的第二处留痕，
    只在 header 缺席时兜底。

    **刻意不回退到 ``config.HARNESS_DEFAULT_MODEL``**：那是「配置声明要跑
    什么」，写进「模型」列等于把声明伪装成观测，`_control_conditions()`
    的一致性核对就永远报不出来。

    返回 ``(主模型, 全部观测到的模型集合)``。子 Agent 换模型时会多发一次
    ``request/header``（实测 q08 有 2 次），所以第二个返回值可能不止一项；
    取第一个是「主会话用的那个」——事件流里第一条请求就是父会话发的。
    """
    seen: list[str] = []
    for ev in events:
        if ev.get("type") != "request/header":
            continue
        cfg = ((ev.get("data") or {}).get("header") or {}).get("config") or {}
        name = str(cfg.get("model") or "").strip()
        if name and name not in seen:
            seen.append(name)
    if not seen:
        for ev in events:
            if ev.get("type") != "request/context":
                continue
            name = str((ev.get("data") or {}).get("model") or "").strip()
            if name and name not in seen:
                seen.append(name)
    return (seen[0] if seen else ""), seen


def classify_events(events: list[dict], projections: dict) -> dict:
    """把 dsh 事件流拆成结构化 trace。"""
    calls: dict[str, dict] = {}
    order: list[dict] = []
    errors: list[str] = []
    benign: list[str] = []
    hist: dict[str, int] = {}
    reasoning_tokens = 0
    session_id = None
    #: 过程轨迹：推理全文、计划快照、审批。dsh 的 assistant/message 里
    #: content[type=reasoning].text 是完整的，原先只被 extract_mentioned_skills
    #: 拿去扫 skill 名，正文本身丢掉了。
    reasoning: list[dict] = []
    todo_snapshots: list[list[dict]] = []
    approvals: list[dict] = []

    for ev in events:
        etype = ev.get("type") or "?"
        hist[etype] = hist.get(etype, 0) + 1
        d = ev.get("data") or {}

        if etype == "tool/call":
            rec = {
                "name": str(d.get("name") or ""),
                "args": d.get("arguments") if d.get("arguments") is not None else "",
                "result": "", "error": "", "status": "running",
            }
            if isinstance(rec["args"], (dict, list)):
                rec["args"] = json.dumps(rec["args"], ensure_ascii=False, indent=1)
            calls[str(d.get("callId"))] = rec
            order.append(rec)

        elif etype == "tool/result":
            m = d.get("message") or {}
            cid = str(m.get("toolCallId") or d.get("callId") or "")
            rec = calls.get(cid)
            if rec is None:
                rec = {"name": "(未配对的 tool/result)", "args": "", "result": "",
                       "error": "", "status": ""}
                order.append(rec)
            rec["result"] = content_text(m.get("content"))
            err = d.get("error")
            if isinstance(err, dict) and (err.get("message") or err.get("code")):
                rec["error"] = str(err.get("message") or err.get("code"))
            elif err:
                rec["error"] = str(err)
            if m.get("isError") and not rec["error"]:
                rec["error"] = rec["result"]
            rec["status"] = "failed" if (rec["error"] or m.get("isError")) else "completed"

        elif etype == "session/created" or etype == "session/resumed":
            session_id = d.get("sessionId") or session_id

        elif etype == "assistant/message":
            msg = d.get("message") or {}
            step = f"turn{d.get('turn')}/step{d.get('step')}"
            for b in msg.get("content") or []:
                if isinstance(b, dict) and b.get("type") == "reasoning":
                    txt = str(b.get("text") or "")
                    if txt.strip():
                        reasoning.append({"step": step, "text": txt})

        elif etype == "todo/write":
            snap = []
            for ti in d.get("todos") or []:
                if isinstance(ti, dict):
                    snap.append({"content": str(ti.get("content") or ti.get("text") or ""),
                                 "status": str(ti.get("status") or "")})
                else:
                    snap.append({"content": str(ti), "status": ""})
            if snap:
                todo_snapshots.append(snap)

        elif etype == "approval/asked":
            approvals.append({
                "seq": len(approvals) + 1,
                "tool": str(d.get("toolName") or d.get("tool") or ""),
                "reason": str(d.get("reason") or ""),
                "id": str(d.get("id") or ""),
            })

        # 用量兜底：有的路径会在事件里带 reasoningTokens
        for path, val in walk(d):
            key = path.rsplit("/", 1)[-1]
            if key in ("reasoningTokens", "reasoning_tokens"):
                try:
                    reasoning_tokens += int(val or 0)
                except (TypeError, ValueError):
                    pass

    # 未收尾的工具调用：把错误信息捞出来。已知无害的那些只进 `benign`——
    # 它们的工具调用状态仍是 failed（明细表里如实可查），但不该把整格从「完成」
    # 拖成「完成(有告警)」，也不该占着「错误信息」列把真正的告警淹掉。
    for rec in order:
        if rec["status"] == "running":
            rec["status"] = "未收尾"
        if rec["status"] == "failed":
            if any(m in str(rec["error"]) for m in BENIGN_TOOL_ERROR_MARKERS):
                benign.append(f"{rec['name']}: {rec['error'][:200]}")
                continue
            errors.append(f"{rec['name']}: {rec['error'][:300]}")

    usage = usage_of(projections)
    usage["reasoning_output_tokens"] = reasoning_tokens
    model, models = observed_model(events)

    return {
        "session_id": session_id,
        "usage": usage,
        "tool_calls": order,
        "final_output": last_assistant_text(events),
        "errors": errors,
        "benign_errors": benign,
        "histogram": hist,
        "event_count": len(events),
        "reasoning": reasoning,
        "todo_snapshots": todo_snapshots,
        "approvals": approvals,
        # 实跑模型。`model` 是主会话用的那个，`models` 是事件流里观测到的全集
        # （子 Agent 换模型时会多出几项）。
        "model": model,
        "models": models,
    }


def usage_of(projections: dict) -> dict:
    """从 projections.tokenUsage 取用量。

    dsh 的字段是 camelCase：{uncachedInputTokens, outputTokens, cacheReadTokens,
    cacheWriteTokens}；没有 reasoningTokens。
    """
    u = (projections or {}).get("tokenUsage") or {}
    try:
        uncached = int(u.get("uncachedInputTokens") or 0)
    except (TypeError, ValueError):
        uncached = 0
    try:
        out = int(u.get("outputTokens") or 0)
    except (TypeError, ValueError):
        out = 0
    try:
        c_read = int(u.get("cacheReadTokens") or 0)
    except (TypeError, ValueError):
        c_read = 0
    try:
        c_write = int(u.get("cacheWriteTokens") or 0)
    except (TypeError, ValueError):
        c_write = 0
    return {
        "input_tokens": uncached,
        "cached_input_tokens": c_read,
        "cache_write_input_tokens": c_write,
        "output_tokens": out,
        "reasoning_output_tokens": 0,
        "total_tokens": uncached + c_read + c_write + out,
    }


def walk(obj, path: str = ""):
    """递归遍历 dict/list，产出 (路径, 值)。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield f"{path}/{k}", v
            yield from walk(v, f"{path}/{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield f"{path}[{i}]", v


def _jsonify(v) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    try:
        return json.dumps(v, ensure_ascii=False, indent=1)
    except Exception:
        return str(v)


# ---------------------------------------------------------------------------
# Skill / 子 Agent 抽取
# ---------------------------------------------------------------------------
# ① 硬证据之一：skill 工具调用（dsh 里形如 {"name":"harness-stock-analysis"}）
SKILL_TOOL_NAMES = {"skill", "load_skill", "use_skill", "skill_load"}
# ② 硬证据之二：读到 skills 目录的路径
SKILL_PATH_RE = re.compile(r"[\\/]skills[\\/]([^\\/\s\"'<>|]+)")
SKILL_FILE_RE = re.compile(r"([A-Za-z0-9][\w.\-]*)[\\/]SKILL\.md", re.I)
# 正文里扫到的 skill 名（harness-* 命名），用于「提及但未加载」
SKILL_NAME_RE = re.compile(r"(harness-[A-Za-z0-9][A-Za-z0-9_\-]{1,60})", re.I)

# 真正会拉起子 Agent 的工具名（不能宽泛匹配 "agent"，否则正文/字段名会误判）
AGENT_TOOL_RE = re.compile(
    r"(spawn_agent|create_agent|delegate|dispatch_agent|subagent|sub_agent"
    r"|task_agent|run_agent|agent_task|new_agent)", re.I)


def extract_skills(tool_calls: list[dict]) -> list[str]:
    """提取「真正被调用」的 skill 名（硬证据：skill 工具调用 / 读 skills 路径）。"""
    found: list[str] = []

    def add(v):
        s = str(v).strip().strip("`'\"")
        if s and s not in found:
            found.append(s)

    for tc in tool_calls:
        name = (tc.get("name") or "").strip()
        args = tc.get("args") or ""
        if name in SKILL_TOOL_NAMES:
            try:
                parsed = json.loads(args)
            except (json.JSONDecodeError, TypeError):
                parsed = None
            if isinstance(parsed, dict) and parsed.get("name"):
                add(parsed["name"])
        for m in SKILL_PATH_RE.finditer(args):
            add(m.group(1))
        for m in SKILL_FILE_RE.finditer(args):
            add(m.group(1))

    return found


def extract_mentioned_skills(events: list[dict]) -> list[str]:
    """从 agent 正文/推理里扫出被「提到」的 harness-* skill 名。

    这些不代表真的加载执行了该 skill（agent 常把候选技能列给用户挑），
    所以单独一列，避免和「调用 Skill 名」混淆。
    """
    found: list[str] = []
    for ev in events:
        if ev.get("type") != "assistant/message":
            continue
        msg = (ev.get("data") or {}).get("message") or {}
        for b in msg.get("content") or []:
            if not isinstance(b, dict) or b.get("type") not in ("text", "reasoning"):
                continue
            for m in SKILL_NAME_RE.findall(str(b.get("text") or "")):
                n = m.strip("-").lower()
                if n and n not in found:
                    found.append(n)
    return found


def extract_subagents(tool_calls: list[dict], projections: dict) -> tuple[list[str], list[str], int]:
    """提取子 Agent 的输入/输出，以及子 Agent 计数。

    只有确证派生了业务子 Agent 才填：工具名命中 AGENT_TOOL_RE，或
    projections.subagentCatalog 里有条目。没有就留空，计数为 0。
    """
    ins: list[str] = []
    outs: list[str] = []
    count = 0

    for tc in tool_calls:
        if AGENT_TOOL_RE.search(tc.get("name") or ""):
            count += 1
            if tc.get("args"):
                ins.append(f"[{tc['name']}] {tc['args']}")
            if tc.get("result"):
                outs.append(f"[{tc['name']}] {tc['result']}")

    for entry in (projections or {}).get("subagentCatalog") or []:
        count += 1
        outs.append(_jsonify(entry))

    return (ins, outs, count) if count else ([], [], 0)


def subagent_totals(items: list[dict]) -> dict:
    """子 Agent 的数值汇总，供汇总表的 Token / 工具 / 耗时列。

    空列表返回全 0，调用方据 ``items`` 是否为空决定写值还是留空。
    """
    tokens = {"input": 0, "output": 0, "cached_read": 0, "cache_write": 0, "total": 0}
    tool_calls = 0
    seconds = 0.0
    for it in items:
        u = it.get("usage") or {}
        tokens["input"] += int(u.get("input_tokens") or 0)
        tokens["output"] += int(u.get("output_tokens") or 0)
        tokens["cached_read"] += int(u.get("cached_input_tokens") or 0)
        tokens["cache_write"] += int(u.get("cache_write_input_tokens") or 0)
        tokens["total"] += int(u.get("total_tokens") or 0)
        tool_calls += len(it.get("tool_calls") or [])
        seconds += float(it.get("seconds") or 0)
    return {"tokens": tokens, "tool_calls": tool_calls, "seconds": seconds}


# ---------------------------------------------------------------------------
# 子 Agent 明细（DSH）
# ---------------------------------------------------------------------------
# **先讲清一件事**：``projections.tokenUsage`` 是**父会话自己**的调用聚合，实测
# **不含**子 Agent——q08 父会话真值 960,448 与 4 个子会话合计 615,524 分属两组
# 互不重叠的 assistant 调用（子会话是独立会话，调用记在各自的会话文件里）。
# 所以合计口径是「父 + 子**相加**」，不是「去重」。这是 DSH 侧最容易搞反的地方。
#
# 另：跑批轮询拿到的 ``session/projections`` 可能**早于**会话终态。q08 就是——
# 父会话在这个快照之后又跑了 3.6 分钟、多了 4 次调用才成稿。判据是
# ``subagentTiming.settledMs == 0``（子 Agent 未收口）却已经 ``turn/end``。
# 这里不修快照，只在诊断里点名，并让 ``build_row`` 用会话最终值覆盖。

#: DSH 家目录。``sessions/`` 下按工作目录分桶，桶内每个会话一个子目录；
#: **子会话的目录与父会话目录同级**。``storages/session_projcache/sessions/``
#: 是未经 zstd 压缩的投影缓存，取用量最省事，且是会话最终值。
DSH_HOME = os.path.expanduser("~/.dsh")
PROJCACHE_DIR = os.path.join(DSH_HOME, "storages", "session_projcache", "sessions")
SESSION_BUCKETS = os.path.join(DSH_HOME, "sessions")

_ZSTD = shutil.which("zstd")


def _catalog_entries(projections: dict) -> list[dict]:
    """把 ``subagentCatalog`` 归一成 ``[{id,label,mode,created_at}]``。

    同一份数据有两种落盘形状，实测都出现过：跑批时网关返回的是**扁平 list**
    （元素带 ``id``），``session_projcache`` 里是 ``{head:{values:[...]}}``
    （元素带 ``childId``）。两种都认，认不出就返回空——不猜。
    """
    cat = (projections or {}).get("subagentCatalog")
    if isinstance(cat, dict):
        vals = ((cat.get("head") or {}).get("values") or [])
    else:
        vals = cat or []
    out: list[dict] = []
    for ent in vals:
        if not isinstance(ent, dict):
            continue
        cid = ent.get("id") or ent.get("childId")
        if not cid:
            continue
        out.append({
            "id": str(cid),
            "label": str(ent.get("label") or ""),
            "mode": str(ent.get("mode") or ""),
            "created_at": ent.get("createdAt") or ent.get("childCreatedAt"),
        })
    return out


def find_session_dir(session_id: str) -> str | None:
    """按会话 id 找它在 ``~/.dsh/sessions/<桶>/`` 下的目录。"""
    if not session_id:
        return None
    hits = glob.glob(os.path.join(SESSION_BUCKETS, "*", session_id))
    return hits[0] if hits else None


def read_session_events(session_id: str, session_dir: str | None = None) -> list[dict]:
    """读一个 DSH 会话的事件流（落盘为 ``session.v4.jsonl.zstd``）。

    解压优先用 ``zstandard`` 模块，没有就退回 ``zstd`` 命令行。用命令行是为了
    **不给跑批脚本添 pip 依赖**：实测跑批用的 venv 里没有 ``zstandard``，而
    Miniforge 的 ``zstd`` 在 PATH 上。两样都没有就返回空列表，由调用方**留空**
    而不是填 0。
    """
    d = session_dir or find_session_dir(session_id)
    if not d:
        return []
    path = os.path.join(d, "session.v4.jsonl.zstd")
    if not os.path.exists(path):
        return []
    raw = b""
    try:
        import zstandard  # type: ignore
        with open(path, "rb") as f:
            raw = zstandard.ZstdDecompressor().stream_reader(f).read()
    except Exception:
        if not _ZSTD:
            return []
        try:
            proc = subprocess.run([_ZSTD, "-d", "-c", path],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError:
            return []
        if proc.returncode != 0:
            return []
        raw = proc.stdout
    events: list[dict] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return events


def projcache_totals(session_id: str) -> dict | None:
    """读 ``session_projcache`` 里某会话的**最终**用量，形状同 ``usage_of()``。

    会话文件同源，比跑批轮询时的快照新。没有这个会话就返回 ``None``。
    """
    if not session_id:
        return None
    path = os.path.join(PROJCACHE_DIR, f"{session_id}.json")
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            rec = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    totals = ((((rec.get("record") or {}).get("rows") or {})
               .get("tokenUsage") or {}).get("val") or {}).get("totals")
    if not isinstance(totals, dict):
        return None
    return usage_of({"tokenUsage": totals})


def usage_from_events(events: list[dict]) -> dict:
    """把事件流里逐次 assistant 调用的 usage 累加起来，形状同 ``usage_of()``。

    ``projcache_totals()`` 的兜底：projcache 被清过时还能从事件流算出用量。
    实测两者相等（子会话 0724efce 都是 9,254 / 4,674 / 44,032）。
    """
    tot = {"uncachedInputTokens": 0, "outputTokens": 0,
           "cacheReadTokens": 0, "cacheWriteTokens": 0}
    for ev in events:
        u = (ev.get("data") or {}).get("usage")
        if not isinstance(u, dict):
            continue
        for k in tot:
            try:
                tot[k] += int(u.get(k) or 0)
            except (TypeError, ValueError):
                pass
    return usage_of({"tokenUsage": tot})


def _events_seconds(events: list[dict]) -> float | None:
    """事件流首末时间差（秒）。取不到返回 None——不猜。"""
    ts = [e.get("time") for e in events if e.get("time")]
    if len(ts) < 2:
        return None
    return round((max(ts) - min(ts)) / 1000.0, 1)


def collect_subagents(session_id: str, projections: dict) -> list[dict]:
    """把一个父会话派生的子 Agent 收成结构化列表（含 token / 工具 / skill）。

    归属靠 ``projections.subagentCatalog[].id`` 直接给，**不用猜**——跑批拿到
    的快照里 catalog 已经是扁平的 4 条 ``{id,label,mode,createdAt}``。

    去哪个目录找子会话：父会话自己的目录是 ``sessions/<桶>/<父会话id>/``，
    子会话的目录是**它的同级兄弟** ``sessions/<桶>/<子会话id>/``。

    提取逻辑只此一份：``build_row`` 和离线回填都调它，避免两处漂移。
    """
    items: list[dict] = []
    pdir = find_session_dir(session_id)
    parent_bucket = os.path.dirname(pdir) if pdir else None
    for ent in _catalog_entries(projections):
        cid = ent["id"]
        cdir = os.path.join(parent_bucket, cid) if parent_bucket else None
        evs = read_session_events(cid, cdir)
        cinfo = classify_events(evs, {}) if evs else {}
        tcs = cinfo.get("tool_calls") or []
        usage = projcache_totals(cid) or (
            usage_from_events(evs) if evs else {})
        if not evs:
            status = "未找到会话文件"
        elif cinfo.get("errors"):
            status = "有错误"
        else:
            status = "完成"
        items.append({
            "key": cid,
            "label": ent["label"] or ent["mode"] or "subagent",
            "status": status,
            "seconds": _events_seconds(evs),
            "usage": usage,
            "tool_calls": tcs,
            "skills": extract_skills(tcs),
            "final_output": (cinfo.get("final_output") or "")[-4000:],
            # 子 Agent 的思考链路。`classify_events` 返回值里本来就有 `reasoning`，
            # 之前只取了 `tool_calls`，思考整段丢弃。用户第 1 项要求
            # 「任何模型输出都完整记录」，这里补上（主 Agent 同款口径）。
            "reasoning": cinfo.get("reasoning") or [],
            "reasoning_chars": sum(
                len(b.get("text") or "") for b in (cinfo.get("reasoning") or [])
            ),
            "inputs": [f"[{tc.get('name') or ''}] {_jsonify(tc.get('args'))}"[:2000]
                       for tc in tcs[:3] if tc.get("args")],
            "outputs": [f"[{tc.get('name') or ''}] {_jsonify(tc.get('result'))}"[:2000]
                        for tc in tcs[-3:] if tc.get("result")],
        })
    return items


# ---------------------------------------------------------------------------
# 过程轨迹抽取（思考 / 计划 / 审批）
# ---------------------------------------------------------------------------
# 汇总表只放摘要（块数、字符数、项数），全文落 PROCESS_SHEET。三个平台各自
# 归一化成同一套 process block：{"kind", "seq", "step", "text", "status"}。

PLAN_TOOL_RE = re.compile(r"(^|[_\-. ])(plan|todo|task_list|update_plan)([_\-.]|$)", re.I)


def extract_plan(tool_calls: list[dict], projections: dict,
                 todo_snapshots: list[list[dict]]) -> dict:
    """归一化「计划」产物。

    优先用 ``projections.todos``（dsh 自己解析好的结构化待办，带状态）；
    没有就退回 ``todo/write`` 事件里最后一次快照；再没有就退回 plan 类工具
    调用的参数原文。都没有就是没有——source="none"，不猜。

    注意 ``projections.plan`` 不是待办列表（实测只有 ``{active, pending}``），
    真正的计划在 ``projections.todos``。
    """
    todos = (projections or {}).get("todos") or []
    if todos:
        items = []
        for ti in todos:
            if isinstance(ti, dict):
                items.append({"content": str(ti.get("content") or ti.get("text") or ""),
                              "status": str(ti.get("status") or "")})
            else:
                items.append({"content": str(ti), "status": ""})
        return {"source": "dsh_projections", "has_plan": True, "items": items,
                "snapshots": len(todo_snapshots) or 1}
    if todo_snapshots:
        return {"source": "dsh_todo_write", "has_plan": True,
                "items": todo_snapshots[-1], "snapshots": len(todo_snapshots)}
    hits = [tc for tc in tool_calls if PLAN_TOOL_RE.search(tc.get("name") or "")]
    if hits:
        return {"source": "dsh_tool_call", "has_plan": True,
                "items": [{"content": (tc.get("args") or "").strip(), "status": ""}
                          for tc in hits],
                "snapshots": len(hits)}
    return {"source": "none", "has_plan": False, "items": [], "snapshots": 0}


def plan_summary(plan: dict) -> str:
    """一行摘要，供汇总表 Plan摘要 列。空计划返回空串。"""
    parts = []
    for it in plan.get("items") or []:
        st = (it.get("status") or "").strip()
        parts.append(it.get("content", "") + (f"[{st}]" if st else ""))
    return "；".join(p for p in parts if p)


def build_process_blocks(reasoning: list[dict], plan: dict,
                         approvals: list[dict]) -> list[dict]:
    """推理全文 + 计划项 + 审批，合成 PROCESS_SHEET 的行。"""
    blocks: list[dict] = []
    for i, b in enumerate(reasoning, start=1):
        blocks.append({"kind": PROCESS_KIND_REASONING, "seq": i,
                       "step": str(b.get("step") or ""),
                       "text": b.get("text") or "", "status": ""})
    for i, it in enumerate(plan.get("items") or [], start=1):
        blocks.append({"kind": PROCESS_KIND_PLAN, "seq": i, "step": "",
                       "text": it.get("content") or "",
                       "status": it.get("status") or ""})
    for a in approvals:
        blocks.append({"kind": PROCESS_KIND_APPROVAL, "seq": a["seq"], "step": "",
                       "text": " | ".join(x for x in (a["tool"], a["reason"]) if x),
                       "status": a["id"]})
    return blocks


# ---------------------------------------------------------------------------
# 产物收集
# ---------------------------------------------------------------------------
def collect_artifacts(workdir: str, t0: float, dest_root: str, qid: str) -> list[str]:
    """把 workdir 下本次运行新增/修改的文件复制到 dest_root/qid/。"""
    if not os.path.isdir(workdir):
        return []
    dest = os.path.join(dest_root, qid)
    copied: list[str] = []

    for root, dirs, files in os.walk(workdir):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", ".dsh")]
        for fn in files:
            src = os.path.join(root, fn)
            try:
                st = os.stat(src)
            except OSError:
                continue
            if st.st_mtime < t0 - 2:      # 运行前就存在的旧文件，跳过
                continue
            rel = os.path.relpath(src, workdir)
            dst = os.path.join(dest, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            try:
                shutil.copy2(src, dst)
                copied.append(os.path.abspath(dst))
            except OSError as exc:
                print(f"  ! 复制产物失败 {src}: {exc}")

    return copied


# ---------------------------------------------------------------------------
# Excel 输出（列与 codex_trace_eval.py 逐列对齐）
# ---------------------------------------------------------------------------
COLUMNS = [
    ("序号", 6),
    ("问题", 46),
    ("开始时间", 20),
    ("结束时间", 20),
    ("总耗时(秒)", 11),
    ("输入Token", 11),
    ("输出Token", 11),
    ("缓存Token(读)", 13),
    ("缓存Token(写)", 13),
    ("推理Token", 11),
    ("总Token", 11),
    ("工具调用数", 10),
    ("调用工具名", 30),
    ("工具入参", 60),
    ("工具返回", 60),
    ("调用Skill名", 26),
    ("提及Skill名", 26),
    ("子Agent输入", 50),
    ("子Agent输出", 50),
    ("最终输出", 90),
    ("产物文件路径", 46),
    ("状态", 12),
    ("错误信息", 46),
    ("Thread ID", 38),
    ("轮次", 8),
    ("原始事件文件", 40),
    # 过程轨迹（后加）。摘要进汇总，全文进 PROCESS_SHEET。
    ("思考块数", 10),
    ("思考字符数", 11),
    ("思考轨迹", 80),
    ("Plan来源", 16),
    ("Plan项数", 9),
    ("Plan快照数", 11),
    ("Plan摘要", 60),
    ("审批", 40),
    ("子Agent数", 10),
    # 子 Agent 的量（后加）。列与其它 runner 的脚本**逐字一致**——报告层与
    # runlog 有一份跨平台列契约，三份不一致就会静默读空。
    ("子AgentToken", 11),
    ("子Agent工具调用数", 12),
    ("子AgentSkill", 26),
    ("子Agent耗时(秒)", 13),
    # 实跑模型（后加）。**观测值**：取自事件流里的 `request/header`
    # （`data.header.config.model`），即 dsh 后端自报的本次路由结果——不是配置里
    # 声明要跑的那个。取不到就留空（`observed_model`），绝不回填配置值冒充观测值。
    ("模型", 26),
]

#: 过程轨迹明细表。思考全文/计划快照/审批各占一行，不塞进汇总，避免长文本
#: 把汇总撑到没法扫读。
PROCESS_SHEET = "思考与计划"
PROCESS_COLUMNS = [("序号", 6), ("问题序号", 9), ("类型", 10), ("序", 6),
                   ("步骤", 12), ("内容", 100), ("状态", 12)]
#: 子 Agent 明细表。与其它 runner 同名同列，空表也要建——各份工作簿结构对称，
#: 下游读取不必按平台分支。
SUBAGENT_SHEET = "子Agent明细"
SUBAGENT_COLUMNS = [
    ("序号", 6), ("问题序号", 9), ("子AgentID", 44), ("标签", 20), ("耗时(秒)", 10),
    ("输入Token", 11), ("输出Token", 11), ("缓存Token(读)", 13), ("总Token", 11),
    ("工具调用数", 10), ("工具名", 34), ("Skill", 22), ("状态", 12),
    # 子 Agent 的思考链路（2026-10-12 加）。与主 Agent 的「思考块数/思考字符数/
    # 思考轨迹」三列同构——用户第 1 项要求任何模型输出都完整记录，子会话不能例外。
    ("思考块数", 10), ("思考字符数", 11), ("思考轨迹", 60),
]
#: 子 Agent 的**逐次**工具调用表。列与主 Agent 的「工具调用明细」同构，只多出
#: 「子AgentID / 子Agent标签」两列做归属——目的就是让子会话能用和父会话一样的
#: 粒度被审。空表也建，理由同 ``SUBAGENT_SHEET``。
#: ⚠️ 写端在这里，读端在 ``eval_suite/ingest/runlog.read_trace_workbook()``；
#: 声明见 ``eval_suite/core/config.py`` 的 ``TRACE_SUBAGENT_TOOL_*``。改一处必须改两处。
SUBAGENT_TOOL_SHEET = "子Agent工具调用明细"
SUBAGENT_TOOL_COLUMNS = [
    ("序号", 6), ("问题序号", 9), ("子AgentID", 44), ("子Agent标签", 20), ("调用序", 8),
    ("工具名", 34), ("工具入参", 70), ("工具返回", 70), ("错误", 40), ("状态", 12),
]
#: PROCESS_SHEET 的「类型」取值。与 eval_suite/core/config.py 的同名常量一致。
PROCESS_KIND_REASONING = "思考"
PROCESS_KIND_PLAN = "计划快照"
PROCESS_KIND_APPROVAL = "审批"

HEADER_FILL = PatternFill("solid", fgColor="1F4E79")
HEADER_FONT = Font(color="FFFFFF", bold=True, size=11)
WRAP_TOP = Alignment(wrap_text=True, vertical="top")
THIN = Side(style="thin", color="BFBFBF")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)


#: 写进单元格之前必须清掉的字符。两类都会让**整份分片写不出来**：
#: * 控制字符 —— openpyxl 的硬规则（``cell.cell.ILLEGAL_CHARACTERS_RE`` =
#:   ``[\x00-\x08\x0b\x0c\x0e-\x1f]``），``ws.cell`` 直接抛 illegal character；
#: * **孤立代理项** —— 半个 emoji（平台事件流里偶发），``wb.save()`` 抛
#:   ``UnicodeEncodeError: '\ud83c' ... surrogates not allowed``。
#: 20261016 批 q50（控制字符）与 q66（孤立代理项）就是这么整格报废的，
#: 而且那一格报废还连带三家平台的合并一起失败。就地清掉的代价是「少几个看不见的
#: 字符」，远小于让这一格连整批轨迹一起没有。
_ILLEGAL_IN_CELL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def clip(s: str) -> str:
    s = s if isinstance(s, str) else str(s)
    s = _ILLEGAL_IN_CELL.sub("", s)
    # ``errors="replace"`` 把孤立代理项换成 ``?``：它编不进 UTF-8，而 xlsx 是 UTF-8。
    s = s.encode("utf-8", "replace").decode("utf-8")
    return s if len(s) <= CELL_LIMIT else s[:CELL_LIMIT] + "\n…[已截断]"


def numbered(items: list[str]) -> str:
    """多值时逐条编号给出。"""
    items = [i for i in items if i and i.strip()]
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    return "\n".join(f"【{i + 1}】{v}" for i, v in enumerate(items))


def _write_header(ws, cols) -> None:
    for c, (title, width) in enumerate(cols, start=1):
        cell = ws.cell(row=1, column=c, value=title)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER
        ws.column_dimensions[get_column_letter(c)].width = width


def write_excel(rows: list[dict], path: str) -> None:
    wb = Workbook()

    # ---------------- sheet 1: 汇总 ----------------
    ws = wb.active
    ws.title = "汇总"
    _write_header(ws, COLUMNS)
    ws.row_dimensions[1].height = 26
    ws.freeze_panes = "C2"

    for r, row in enumerate(rows, start=2):
        for c, (title, _) in enumerate(COLUMNS, start=1):
            cell = ws.cell(row=r, column=c, value=clip(str(row.get(title, ""))))
            cell.alignment = WRAP_TOP
            cell.border = BORDER
        ws.row_dimensions[r].height = 150

    # ---------------- sheet 2: 工具调用明细 ----------------
    ws2 = wb.create_sheet("工具调用明细")
    detail_cols = [("序号", 6), ("问题序号", 9), ("调用序", 8), ("工具名", 34),
                   ("工具入参", 70), ("工具返回", 70), ("错误", 40), ("状态", 12)]
    _write_header(ws2, detail_cols)
    ws2.freeze_panes = "A2"

    r = 2
    for row in rows:
        for i, tc in enumerate(row.get("_tool_calls", []), start=1):
            vals = [row["序号"], row["序号"], i, tc["name"], tc["args"],
                    tc["result"], tc["error"], tc["status"]]
            for c, v in enumerate(vals, start=1):
                cell = ws2.cell(row=r, column=c, value=clip(str(v)))
                cell.alignment = WRAP_TOP
                cell.border = BORDER
            r += 1

    # ---------------- sheet 3: 思考与计划 ----------------
    # 思考全文/计划项/审批各占一行。汇总表放摘要，这张表放全文，避免长文本
    # 把汇总撑到没法扫读。
    ws4 = wb.create_sheet(PROCESS_SHEET)
    _write_header(ws4, PROCESS_COLUMNS)
    ws4.freeze_panes = "A2"

    r = 2
    for row in rows:
        for b in row.get("_process_blocks", []):
            vals = [row["序号"], row["序号"], b["kind"], b["seq"], b["step"],
                    b["text"], b["status"]]
            for c, v in enumerate(vals, start=1):
                cell = ws4.cell(row=r, column=c, value=clip(str(v)))
                cell.alignment = WRAP_TOP
                cell.border = BORDER
            r += 1

    # ---------------- sheet 4: 子Agent明细 ----------------
    # 每个子会话一行。DSH 确实会派生子 Agent（实测 q08 4 个 / 18 次工具调用），
    # 逐次调用的 I/O 在下一张表。
    ws5 = wb.create_sheet(SUBAGENT_SHEET)
    _write_header(ws5, SUBAGENT_COLUMNS)
    ws5.freeze_panes = "A2"

    r = 2
    for row in rows:
        for it in row.get("_subagents", []):
            u = it.get("usage") or {}
            secs = it.get("seconds")
            vals = [
                row["序号"], row["序号"], it.get("key", ""), it.get("label", ""),
                f"{secs:.1f}" if secs else "",
                u.get("input_tokens", ""), u.get("output_tokens", ""),
                u.get("cached_input_tokens", ""), u.get("total_tokens", ""),
                len(it.get("tool_calls") or []),
                numbered([c.get("name", "") for c in it.get("tool_calls") or []]),
                numbered(it.get("skills") or []),
                it.get("status", ""),
                len(it.get("reasoning") or []),
                it.get("reasoning_chars", 0),
                "\n".join(str(b.get("text") or "") for b in (it.get("reasoning") or [])),
            ]
            for c, v in enumerate(vals, start=1):
                cell = ws5.cell(row=r, column=c, value=clip(str(v)))
                cell.alignment = WRAP_TOP
                cell.border = BORDER
            r += 1

    # ---------------- sheet 5: 子Agent工具调用明细 ----------------
    # 数据已经在 row["_subagents"][*]["tool_calls"] 里（classify_events 与主会话
    # 同一口径），这张表只是把它落盘——之前只写了 len() 和工具名，逐次 I/O 丢了。
    ws6 = wb.create_sheet(SUBAGENT_TOOL_SHEET)
    _write_header(ws6, SUBAGENT_TOOL_COLUMNS)
    ws6.freeze_panes = "A2"

    r = 2
    for row in rows:
        for it in row.get("_subagents", []):
            for i, tc in enumerate(it.get("tool_calls") or [], start=1):
                vals = [row["序号"], row["序号"], it.get("key", ""), it.get("label", ""),
                        i, tc.get("name", ""), tc.get("args", ""), tc.get("result", ""),
                        tc.get("error", ""), tc.get("status", "")]
                for c, v in enumerate(vals, start=1):
                    cell = ws6.cell(row=r, column=c, value=clip(str(v)))
                    cell.alignment = WRAP_TOP
                    cell.border = BORDER
                r += 1

    # ---------------- sheet 6: 诊断 ----------------
    ws3 = wb.create_sheet("诊断")
    diag_cols = [("序号", 6), ("问题", 40), ("事件类型直方图", 60),
                 ("解析失败行", 40), ("服务端日志/错误摘要", 70), ("session meta 文件", 50)]
    _write_header(ws3, diag_cols)
    for r, row in enumerate(rows, start=2):
        vals = [
            row["序号"],
            row["问题"][:200],
            json.dumps(row.get("_histogram", {}), ensure_ascii=False),
            "\n".join(row.get("_bad_lines", []))[:2000],
            row.get("_notes", "")[:3000],
            row.get("_meta", ""),
        ]
        for c, v in enumerate(vals, start=1):
            cell = ws3.cell(row=r, column=c, value=clip(str(v)))
            cell.alignment = WRAP_TOP
            cell.border = BORDER

    wb.save(path)


# ---------------------------------------------------------------------------
# 单题处理流水线
# ---------------------------------------------------------------------------
def build_row(rec: dict, artifact_root: str) -> dict:
    events: list[dict] = []
    bad_lines: list[str] = []
    if os.path.exists(rec["events_path"]):
        with open(rec["events_path"], "rb") as f:
            text = f.read().decode("utf-8", errors="replace")
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                bad_lines.append(line[:300])

    info = classify_events(events, rec.get("projections") or {})
    tool_calls = info["tool_calls"]
    skills = extract_skills(tool_calls)
    mentioned = extract_mentioned_skills(events)
    sub_in, sub_out, sub_count = extract_subagents(tool_calls, rec.get("projections") or {})

    # 子 Agent 的数值明细。归属走 projections.subagentCatalog，用量走会话文件 /
    # projcache——两边都是硬证据，不靠猜。留空而不是填 0：留空是「没有这项」，
    # 填 0 会被下游读成「派生了但没花钱」。
    sub_items = collect_subagents(rec.get("session_id") or "", rec.get("projections") or {})
    sub_tot = subagent_totals(sub_items)
    if sub_count and not sub_items:
        err_msgs_note_sub = (
            f"⚠ 检测到 {sub_count} 处派生类痕迹，但取不到子会话明细"
            "（会话文件或 projcache 缺失）；子 Agent 的 token 列留空待核实")
    else:
        err_msgs_note_sub = ""

    # 过程轨迹：推理全文 / 计划 / 审批
    reasoning = info.get("reasoning") or []
    plan = extract_plan(tool_calls, rec.get("projections") or {},
                        info.get("todo_snapshots") or [])
    approvals = info.get("approvals") or []
    process_blocks = build_process_blocks(reasoning, plan, approvals)

    invoked_lower = {s.lower() for s in skills}
    mentioned_only = [s for s in mentioned if s not in invoked_lower]

    artifacts = collect_artifacts(rec["workdir"], rec["t0"], artifact_root, rec["qid"])

    final_output = info["final_output"]
    if artifacts:
        final_output = (final_output or "").rstrip() + "\n\n【产物文件】\n" + "\n".join(
            f"- {p}" for p in artifacts
        )

    usage = info["usage"]

    # 快照可能早于会话终态：跑批的轮询在父会话第一次 turn/end 就收工了，而并行的
    # 子 Agent 还没回灌，父会话随后又跑了几分钟才成稿（q08：快照停在 13:39:18，
    # 会话到 13:42:55，少 4 次调用 / 少 65.8% token）。以会话最终值为准，
    # 并把差额写进诊断——静默替换会让「token 效率」这一维失去可比性。
    _truth = projcache_totals(rec.get("session_id") or "")
    _snap_tot = int(usage.get("total_tokens") or 0)
    _true_tot = int((_truth or {}).get("total_tokens") or 0)
    if _true_tot > _snap_tot:
        usage = dict(_truth)
        err_msgs_note_usage = (
            f"⚠ 轮询快照的用量（{_snap_tot:,}）低于会话最终值（{_true_tot:,}，"
            f"+{(_true_tot - _snap_tot) / _snap_tot * 100:.1f}%）：轮询在父会话首次 "
            "turn/end 时收工，未等子 Agent 收口。已改用会话最终值")
    else:
        err_msgs_note_usage = ""

    # 工具被拦检测（dsh 侧对应审批/沙箱拒绝）
    benign_note = ""
    if info.get("benign_errors"):
        benign_note = ("无害工具告警（不计入失败、不翻转状态；工具调用明细里仍可查）："
                       + "、".join(dict.fromkeys(
                           e.split(": ", 1)[0] for e in info["benign_errors"])))
    err_msgs = list(info["errors"])
    if benign_note:
        # 如实披露（这一列是「错误信息」，不是「导致失败的错误」），但**不改状态**：
        # 状态由 `info["errors"]` 决定，那条链上没有无害告警。披露与判败分开，
        # 与 codex 版的 BENIGN_ITEM_ERRORS 同一口径。
        err_msgs.append(benign_note)
    if rec.get("subagent_recovered"):
        # 如实披露：子 Agent 从未回灌，这一格的答案里少了那部分子 Agent 的数据。
        err_msgs.append("↻ 子 Agent 长时间未回灌，已投递收口指令让模型自行收尾"
                        "（答案可能不含子 Agent 本该提供的那部分数据）")
    if rec.get("truncated"):
        # 如实披露（和 benign_note 同一口径：这一列是「错误信息」，不是「导致失败的
        # 错误」）。状态仍由 `info["errors"]` 决定；续写后**仍**被截断的走下面
        # 「未完成(输出被截断)」那条分支。
        err_msgs.append("↻ 本题曾因输出长度上限（turn/end reason=max-tokens）被截断，"
                        "已在同一 session 内自动续写")
    if rec["spawn_error"]:
        err_msgs.insert(0, rec["spawn_error"])
    if rec.get("attempts", 1) > 1:
        err_msgs.insert(0, f"⚠ 本题经历 {rec['attempts']} 次尝试；"
                           f"前 {rec['attempts'] - 1} 次因基础设施故障（瞬时/网关拒收请求体）作废"
                           f"（失败现场留档于 {rec['qid']}.attempt*.jsonl）")
    denied: list[str] = []
    for tc in tool_calls:
        blob = f"{tc['error']} {tc['result']}"
        if ("approval" in blob and ("denied" in blob or "rejected" in blob)) \
                or "requires approval" in blob:
            denied.append(tc["name"])
    if denied:
        err_msgs.append("⚠ 以下工具因审批/沙箱被拒绝："
                        + "、".join(dict.fromkeys(denied)))
    if err_msgs_note_sub:
        err_msgs.append(err_msgs_note_sub)
    if err_msgs_note_usage:
        err_msgs.append(err_msgs_note_usage)

    # 状态
    if rec["spawn_error"]:
        status = "启动失败"
    elif rec["timed_out"]:
        status = "超时"
    elif rec.get("idle_stalled"):
        status = "空转无进展"
        err_msgs.append(
            "⏹ 事件流静默超过 --idle-stall 后按现状收工：会话不再产出事件，"
            "收尾判据（作答后再看一次 turn/end）永远不成立，继续等只是白等 --timeout。"
            "这一格的时间窗与另外两个平台不可比，用时/轮次类指标按不可信读。")
    elif rec.get("stalled"):
        status = "澄清挂起"
        err_msgs.append(
            "⚠ 澄清提问长期停在 open：模型给 ask_user_question 传了 timeout=-1，"
            "工具走阻塞路径等交互式 UI，无头脚本无法作答（userQuestions/answer "
            "只接受 continued）。派生 preset 里的人设已禁止 -1，可加 --no-ask-timeout-note "
            "关掉该约束以还原原始行为。")
    elif denied:
        status = "完成(工具被拦)"
    elif needs_clarification(info["final_output"]):
        status = "未完成(停在确认)"
        err_msgs.append("⚠ 最终输出仍是向用户的澄清提问，自动续答轮次已用尽；"
                        "可调大 --max-followups 或改 --reply 再跑")
    elif rec.get("truncated_unrecovered"):
        status = "未完成(输出被截断)"
        err_msgs.append("⚠ 最后一轮仍被输出长度上限截断（turn/end reason=max-tokens），"
                        "自动续写轮次已用尽——正文只写到一半，不是答完；"
                        "可调大 --max-followups 或调小交付物粒度再跑")
    elif info["errors"]:
        status = "完成(有告警)"
    else:
        status = "完成"

    notes = ""
    if rec["spawn_error"]:
        notes = rec["spawn_error"]
    if benign_note:
        notes = (notes + "\n" if notes else "") + benign_note
    if info["errors"]:
        notes = (notes + "\n" if notes else "") + "\n".join(info["errors"])[:3000]

    return {
        "序号": rec["idx"],
        "问题": rec["question"],
        "开始时间": rec["started"].strftime("%Y-%m-%d %H:%M:%S"),
        "结束时间": rec["ended"].strftime("%Y-%m-%d %H:%M:%S"),
        "总耗时(秒)": f"{rec['elapsed']:.1f}",
        "输入Token": usage["input_tokens"],
        "输出Token": usage["output_tokens"],
        "缓存Token(读)": usage["cached_input_tokens"],
        "缓存Token(写)": usage["cache_write_input_tokens"],
        "推理Token": usage["reasoning_output_tokens"],
        "总Token": usage["total_tokens"],
        "工具调用数": len(tool_calls),
        "调用工具名": numbered([tc["name"] for tc in tool_calls]),
        "工具入参": numbered([tc["args"] for tc in tool_calls]),
        "工具返回": numbered([tc["result"] for tc in tool_calls]),
        "调用Skill名": numbered(skills),
        "提及Skill名": numbered(mentioned_only),
        "子Agent输入": numbered(sub_in),
        "子Agent输出": numbered(sub_out),
        "最终输出": final_output,
        "产物文件路径": numbered(artifacts),
        "状态": status,
        "错误信息": numbered(err_msgs),
        "Thread ID": rec.get("session_id") or "",
        "轮次": rec.get("rounds", 1),
        "原始事件文件": os.path.abspath(rec["events_path"]),
        "思考块数": len(reasoning),
        "思考字符数": sum(len(b["text"]) for b in reasoning),
        "思考轨迹": "\n\n".join(b["text"] for b in reasoning),
        "Plan来源": plan["source"],
        "Plan项数": len(plan.get("items") or []),
        "Plan快照数": plan.get("snapshots", 0),
        "Plan摘要": plan_summary(plan),
        "审批": numbered([f"[{a['tool']}] {a['reason']}".strip()
                         for a in approvals]) if approvals else "",
        "子Agent数": sub_count,
        "子AgentToken": sub_tot["tokens"]["total"] if sub_items else "",
        "子Agent工具调用数": sub_tot["tool_calls"] if sub_items else "",
        "子AgentSkill": numbered(sorted({s for it in sub_items
                                         for s in (it.get("skills") or [])}))
                        if sub_items else "",
        "子Agent耗时(秒)": (f"{sub_tot['seconds']:.1f}"
                          if sub_items and sub_tot["seconds"] else ""),
        "模型": info.get("model") or "",
        "_subagents": sub_items,
        "_tool_calls": tool_calls,
        "_process_blocks": process_blocks,
        "_histogram": info["histogram"],
        "_bad_lines": bad_lines,
        "_notes": notes,
        "_meta": os.path.abspath(rec["meta_path"]),
    }


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main() -> int:
    try:  # Windows 控制台默认 GBK，中文/emoji 会炸
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    ap = argparse.ArgumentParser(description="评测题集 · dsh 全链路 trace 采集")
    ap.add_argument("-p", "--profile", default="web",
                    help="dsh profile（默认 web——只有它挂载 agent-preset 注册表）")
    ap.add_argument("--preset", default="",
                    help=f"agent preset id（默认自动派生 {EVAL_PRESET_ID}）")
    ap.add_argument("--ask-mode", default="timed", choices=["timed", "legacy"],
                    help="ask_user_question 工具模式（默认 timed：非交互下可远程作答）")
    ap.add_argument("--ask-timeout", type=int, default=1,
                    help="timed 提问的前台等待秒数（默认 1，越小越快进入可远程作答状态）")
    ap.add_argument("--no-ask-timeout-note", action="store_true",
                    help="不在派生 preset 的人设里追加「禁止 timeout=-1」约束"
                         "（加了这个约束，模型的原始行为会被改动；不加则偶发 -1 阻塞）")
    ap.add_argument("--approval-mode", default="deny", choices=["deny", "ask"],
                    help="审批策略（默认 deny）：deny 会把 patch 里的 permission 预设表"
                         "改成 approval: never，于是提权申请立刻被拒而不是挂起；"
                         "ask 保留 DSH 默认值（无应答者时审批会一直排队，实测挂到 300s 看门狗）")
    ap.add_argument("--no-approval-note", action="store_true",
                    help="不在派生 preset 的人设里追加「禁止设置 sandbox_permissions」约束"
                         "（与 --approval-mode deny 配套；notice 让模型根本不申请提权）")
    ap.add_argument("--inflight-stall", type=int, default=INFLIGHT_STALL_SECONDS,
                    help="「一步已起步、还没走完」（生成中的 step / 没回结果的 "
                         "tool/call）期间允许的最长事件流静默，秒（默认 %d）。"
                         "与另三个 runner 同口径：--idle-stall 的 60 秒闸只抓"
                         "「什么都没有」的空转，抓不到正在生成的模型"
                         % INFLIGHT_STALL_SECONDS)
    ap.add_argument("--open-stall", type=int, default=300,
                    help="提问连续处于 open（工具阻塞）多久后放弃等待，秒（默认 300，"
                         "0=不放弃）。必须**大于模型给 ask_user_question 传的窗口**："
                         "实测模型会传 60/90/120/180 秒，传 180 时正好与默认值打平、"
                         "谁先到看运气，所以留到 300")
    ap.add_argument("--idle-stall", type=int, default=0,
                    help="事件流静默多久判「无进展」按现状收工，秒（默认 0=关闭；"
                         "跑批侧由 [trace] idle_stall_seconds 传 60）。"
                         "子 Agent 未收口时不豁免、只把阈值抬到 SUBAGENT_GRACE；"
                         "澄清提问挂着时也不吃这道闸，改由 --open-stall 收口"
                         "（理由见 run_query 里 ⓪b 的注释）")
    ap.add_argument("--approval-stall", type=int, default=90,
                    help="审批请求（approval/asked）挂起多久判「无人应答」收工，秒"
                         "（默认 90，0=关闭）。无 UI 环境下没人能批提权申请，"
                         "这种静默只有这条看门狗能说清原因；"
                         "根治靠 --approval-mode deny")
    ap.add_argument("--base-url", default="",
                    help="复用已在运行的 dsh web（如 http://127.0.0.1:3080），"
                         "需同时给 --token")
    ap.add_argument("--token", default="",
                    help="dsh web 启动令牌（控制台打印的 ?token= 后面那串）")
    ap.add_argument("--timeout", type=int, default=900,
                    help="单题**固定作答窗口**秒数（0 = 不限墙钟，默认 0）。"
                         "与 eval_suite/core/config.TRACE_TIMEOUT_SECONDS 一致；"
                         "0 时死活由 --idle-stall / --open-stall / --approval-stall 判")
    ap.add_argument("--poll", type=int, default=3, help="事件轮询间隔秒数（默认 3）")
    ap.add_argument("--max-followups", type=int, default=2,
                    help="自动续答的最大轮数（默认 2，0=关闭）：澄清作答与"
                         "「被输出长度上限截断后续写」共用这个额度")
    ap.add_argument("--reply", default="",
                    help="自动续答时发送的答复（默认：按推荐项 1 直接执行）")
    ap.add_argument("--continue-reply", default="",
                    help="被输出长度上限截断后续写时发送的指令"
                         "（默认：接着上一轮位置继续写，先落盘再给摘要）")
    ap.add_argument("--subagent-reply", default="",
                    help="子 Agent 长时间未回灌时发送的收口指令"
                         "（默认：别等了，用已有数据自己把结果写完）")
    ap.add_argument("--max-subagent-recoveries", type=int,
                    default=int(MAX_SUBAGENT_RECOVERIES),
                    help="子 Agent 未回灌时最多投几次收口指令（默认 1，0=关闭）。"
                         "与 --max-followups 分开计数：澄清是澄清，子 Agent 卡住是另一回事")
    ap.add_argument("--only", default="", help="只跑指定题号，如 1,2,3")
    ap.add_argument("--questions", default="", help="外部题目 JSON 文件（字符串数组）")
    ap.add_argument("--questions-xlsx", default="",
                    help="外部题目 xlsx，读表头为 query 的列；"
                         "默认自动查找脚本同目录下的 testset.xlsx（历史名 测试集.xlsx 仍兼容）")
    ap.add_argument("--out", default="", help="输出 xlsx 路径")
    ap.add_argument("--run-dir", default="dsh_runs",
                    help="运行目录（默认 dsh_runs——刻意与 codex 版的 runs/ 分开，"
                         "免得两边互相覆盖原始事件流）")
    ap.add_argument("--artifact-dir", default="dsh_artifacts",
                    help="产物目录（默认 dsh_artifacts）")
    ap.add_argument("--keep-generated", action="store_true",
                    help="保留派生的 harness-eval preset（默认退出时删除）")
    ap.add_argument("--preflight", action="store_true",
                    help="先跑一道探针题验证取数工具是否真的跑通")
    args = ap.parse_args()

    dsh_bin = resolve_dsh()
    base = os.path.dirname(os.path.abspath(__file__))

    # 测试集来源优先级：
    #   --questions(JSON) > --questions-xlsx > 脚本目录下的 testset.xlsx > 内置 12 题
    questions = QUESTIONS
    source = f"内置 {len(QUESTIONS)} 题"
    xlsx = args.questions_xlsx
    if not xlsx:
        # 优先 ASCII 名，历史名「测试集.xlsx」仍作为兼容回退。
        for name in ("testset.xlsx", "测试集.xlsx"):
            cand = os.path.join(base, name)
            if os.path.exists(cand):
                xlsx = cand
                break
    if args.questions:
        with open(args.questions, encoding="utf-8") as f:
            questions = json.load(f)
        source = f"{args.questions}（{len(questions)} 题）"
    elif xlsx and os.path.exists(xlsx):
        questions = load_questions_from_excel(xlsx)
        source = f"{xlsx} 的 query 列（{len(questions)} 题）"

    selected = None
    if args.only:
        selected = {int(x) for x in re.split(r"[,\s]+", args.only.strip()) if x}

    run_dir = os.path.join(base, args.run_dir)
    artifact_root = os.path.join(base, args.artifact_dir)
    os.makedirs(run_dir, exist_ok=True)
    os.makedirs(artifact_root, exist_ok=True)

    print(f"dsh      : {dsh_bin}")
    print(f"profile  : {args.profile}")
    print(f"测试集   : {source}")
    print(f"run_dir  : {run_dir}")

    # ---- 服务：自起 or 复用 ----
    server: DshServer | None = None
    generated_preset: str | None = None
    preset = args.preset
    try:
        if args.base_url:
            if not args.token:
                print("⚠ 复用已运行的服务需要 --token（启动令牌是每进程内存态，"
                      "重启后失效）。请把控制台打印的 ?token= 那串给过来。")
                return 2
            url = args.base_url.rstrip("/") + "/?token=" + args.token

            class _NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *a, **k):
                    return None

            try:
                urllib.request.build_opener(_NoRedirect).open(
                    urllib.request.Request(url, headers={"Accept": "*/*"}), timeout=60)
                cookie = None
            except urllib.error.HTTPError as e:
                cookie = e.headers.get("Set-Cookie")
            if not cookie:
                print("⚠ 令牌换 cookie 失败")
                return 2
            client = DshClient(args.base_url, cookie)
            if not preset:
                sys.exit("复用服务时必须用 --preset 指定 agent preset id")
            print(f"复用服务 : {args.base_url}  preset={preset}")
        else:
            print("\n=== 准备 preset ===")
            patch_path = ""
            if not preset:
                if args.ask_mode == "legacy":
                    sys.exit("ask-mode=legacy 必须用 --preset 指定原生 agent preset id"
                             "（注意：非交互下澄清会挂起，建议 --max-followups 0）")
                else:
                    notes: list[str] = []
                    if not args.no_ask_timeout_note:
                        notes.append(PERSONA_ASK_NOTE)
                    if not args.no_approval_note:
                        notes.append(PERSONA_APPROVAL_NOTE)
                    preset, patch_path, generated_preset = build_eval_preset(
                        args.profile, args.ask_mode, args.ask_timeout, run_dir,
                        notes or None,
                        approval_mode=args.approval_mode)
                    print(f"  patch：{patch_path}")
            else:
                print(f"  使用指定 preset：{preset}")

            print("\n=== 启动 dsh web ===")
            server = DshServer(dsh_bin, args.profile, patch_path,
                               os.path.join(run_dir, "_dsh_web.log"))
            base_url, client = server.start()
            print(f"  服务：{base_url}  preset={preset}")

        # ---- 预检 ----
        if args.preflight:
            print("\n=== 预检：验证取数工具链路 ===")
            rec = run_query(client, 0, "恒生电子最新股价", preset=preset,
                            timeout=min(args.timeout, 420), poll=args.poll,
                            run_dir=run_dir, max_followups=args.max_followups,
                            reply=args.reply or None,
                            subagent_reply=args.subagent_reply or None,
                            max_subagent_recoveries=args.max_subagent_recoveries,
                            continue_reply=args.continue_reply or None,
                            open_stall=args.open_stall, idle_stall=args.idle_stall,
                            inflight_stall=args.inflight_stall,
                            approval_stall=args.approval_stall)
            info = classify_events(read_events_file(rec["events_path"]),
                                   rec.get("projections") or {})
            calls = info["tool_calls"]
            ok = [t for t in calls if t["status"] == "completed" and not t["error"]]
            failed = [t for t in calls if t["error"] or t["status"] == "failed"]
            if not ok or failed:
                print("\n❌ 预检失败：取数工具没有成功执行。")
                for t in failed[:3]:
                    blob = (t["error"] or t["result"] or "").replace("\n", " ")
                    print(f"   - {t['name']} [{t['status']}]: {blob[:220]}")
                return 2
            print(f"\n✅ 预检通过：工具调用 {len(calls)} 次（成功 {len(ok)} 次），"
                  f"最终输出 {len(info['final_output'])} 字符。")

        # ---- 跑题 ----
        tasks = [(i, q) for i, q in enumerate(questions, start=1)
                 if selected is None or i in selected]
        rows: list[dict] = []
        for i, q in tasks:
            rec: dict = {}
            for attempt in range(1, MAX_ATTEMPTS + 1):
                rec = run_query(client, i, q, preset=preset, timeout=args.timeout,
                                poll=args.poll, run_dir=run_dir,
                                max_followups=args.max_followups,
                                reply=args.reply or None,
                                subagent_reply=args.subagent_reply or None,
                                max_subagent_recoveries=args.max_subagent_recoveries,
                                continue_reply=args.continue_reply or None,
                                open_stall=args.open_stall,
                                idle_stall=args.idle_stall,
                                inflight_stall=args.inflight_stall,
                                approval_stall=args.approval_stall)
                rec["attempts"] = attempt
                reason = transient_failure(rec)
                # 网关拒收请求体（配置/协议不兼容）与真·瞬时故障分开报，免得把
                # "脚本该改配置"误读成"网关在抖动"。
                kind = ("网关拒收请求体（配置/协议不兼容）"
                        if reason and any(m.lower() in reason.lower()
                                          for m in CONFIG_REJECT_MARKERS)
                        else "基础设施瞬时故障")
                if reason is not None and attempt < MAX_ATTEMPTS:
                    print(f"[q{i:02d}] ⚠ {kind}"
                          f"（第 {attempt}/{MAX_ATTEMPTS} 次尝试）：{reason} → 重跑该题")
                    archive_attempt(run_dir, i, attempt)
                    continue
                if reason is not None:
                    print(f"[q{i:02d}] ⚠ {kind}，"
                          f"{MAX_ATTEMPTS} 次尝试后仍失败：{reason}")
                elif terminal_error(rec) is not None:
                    print(f"[q{i:02d}] ! 以错误态终止，但不属瞬时故障，不重试："
                          f"{terminal_error(rec) or '（无详情）'}")
                break
            rows.append(build_row(rec, artifact_root))

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = args.out or os.path.join(base, f"dsh_trace_{stamp}.xlsx")
        write_excel(rows, out_path)

        print(f"\n{'=' * 78}")
        print(f"完成 {len(rows)} 题。Excel 已生成：\n  {out_path}")
        print(f"原始事件流：{run_dir}")
        print(f"文件产物  ：{artifact_root}")
        return 0
    finally:
        if server is not None:
            server.stop()
        if generated_preset and not args.keep_generated:
            try:
                os.remove(generated_preset)
                print(f"已清理派生 preset：{generated_preset}")
            except OSError as exc:
                print(f"! 清理派生 preset 失败（可手动删除）：{generated_preset} ({exc})")


def read_events_file(path: str) -> list[dict]:
    out: list[dict] = []
    if not os.path.exists(path):
        return out
    with open(path, "rb") as f:
        text = f.read().decode("utf-8", errors="replace")
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


if __name__ == "__main__":
    sys.exit(main())
