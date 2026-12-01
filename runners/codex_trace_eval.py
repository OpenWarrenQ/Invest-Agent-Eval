#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
批量测试集 · codex CLI 全链路 Trace 采集脚本
=============================================

用途
----
对给定的批量测试集（默认 12 题），逐题调用 codex CLI：

    codex exec --json "<query>"            # 需要具名配置时再加 -p <profile>

**每题都是独立的 codex 会话**（每次 `codex exec` 都会新建一个 thread，
不共享上下文），采集一次 query 的完整链路 trace，汇总成 Excel。

采集到的列
----------
序号 / 问题 / 开始时间 / 结束时间 / 总耗时(秒) /
输入Token / 输出Token / 缓存Token(读) / 缓存Token(写) / 推理Token / 总Token /
工具调用数 / 调用工具名 / 工具入参 / 工具返回 /
调用Skill名 / 提及Skill名 / 子Agent输入 / 子Agent输出 /
最终输出 / 产物文件路径 / 状态 / 错误信息 / Thread ID / 轮次 / 原始事件文件

几个容易搞混的列，口径如下（都是实测校准过的）：

- **调用Skill名** vs **提及Skill名**
  「调用」只认硬证据：事件流里有 skill_name/skill_id 字段，或工具参数里出现读
  `…/skills/<name>/…`、`<name>/SKILL.md` 的路径。「提及」是从 agent 正文里扫出的
  `harness-*` 名字——实测 q04/q07/q08/q12 只是把候选技能列给用户挑，并没执行，
  所以它们只出现在「提及」列，不再混进「调用」列。

- **子Agent输入/输出**
  只有确证派生了业务子 Agent 才填：工具名命中 spawn/delegate/subagent 等，或出现
  `subagent_input/output` 字段，或存在 session_meta 里 `parent_thread_id` 指向本题
  主会话的独立 rollout。实测这 12 题**主 Agent 全程没派子 Agent**（配置里登记了
  `data_executor` 但没用上），所以这两列正常就是空的。
  注意：codex 的审批「评审」会话（thread_source=guardian_review）也带
  parent_thread_id，它是审批基础设施，已显式排除，不能算子 Agent。

- **轮次**
  见下面「非交互下的澄清死锁」。

产物处理
--------
每题在独立工作目录 `runs/qNN/` 中执行；执行结束后把该目录下**新增/修改的文件**
复制到 `artifacts/qNN/`，并把绝对路径追加进「最终输出」列。

输出
----
- `codex_trace_<时间戳>.xlsx`     汇总表（「汇总」「工具调用明细」「思考与计划」「子Agent明细」「子Agent工具调用明细」「诊断」）
- `runs/qNN.jsonl`                每题原始 --json 事件流（用于校准/复核）
- `runs/qNN.stderr.txt`           每题 stderr
- `artifacts/qNN/`                每题文件产物

测试集来源（优先级从高到低）
----------------------------
1. `--questions <json>`      外部 JSON 字符串数组
2. `--questions-xlsx <xlsx>` 外部 xlsx，取表头为 query 的列
3. 脚本同目录下的 `testset.xlsx`（自动查找；历史名 `测试集.xlsx` 仍兼容）
4. 内置 12 题

非交互下的澄清死锁（实测问题）
------------------------------
业务人设要求遇到歧义先向用户确认（阻塞澄清，给 2~4 个候选）。但 `codex exec`
是一次性非交互调用，没人回答，于是整题停在「请选择 1~4」，表现为**任务没跑完**。
实测 12 题里有 8 题这样收尾。

处理方式：识别出最终输出是澄清提问后，在**同一个会话**里追加一轮默认答复——

    codex exec resume <thread_id> --json -c … "按推荐方案直接执行"

最多 `--max-followups` 轮（默认 2）。全程只有一次对话，符合「每个 query 独立
对话」的约束；续答轮次的 token/耗时累加到同一行，「轮次」列给出实际轮数。

⚠ `codex exec resume` **没有 -p/--profile**（实测 0.154.0），不补配置的话续答会退回
基础 config.toml：gildata MCP 不注册、multi_agent 关闭，等于没法干活。脚本因此读
`$CODEX_HOME/<profile>.config.toml`，把 `[mcp_servers.*]`/`[features]`/`[agents.*]`
转成 `-c k=v` 一并传给 resume（token 等敏感值从 profile 读，不写死在脚本里）。


**2026-10-29 补：停在一份「计划」上也照样续答。** 业务技能说明里有
「T3 → 路由=plan(待确认)」的规则，Codex 在非交互批处理里会照着"先把口径和计划
摆出来、请用户确认后再取数"收工——正文既不是提问、也不阻塞，退出码 0，于是被当
"完成"打了分（20261027 批的 LEG-002 7.46 / PRE-001 5.90 / LEG-030 9.10，三格的
工具调用**全是 shell**、一次 MCP 取数都没有）。现在由 ``plan_confirmation_stall``
认出来，并用 ``PLAN_CONFIRM_REPLY`` 在同一会话里续一轮（"计划已确认，直接执行"）；
续答用尽仍是计划 → 状态 ``未完成(停在确认)``（它落进 ``metrics._FAIL_TOKENS``，
不会被当成有效作答计分）。

乱码还原（实测根因）
--------------------
Agent 用 PowerShell `Get-Content` 读 UTF-8 文件时按 ANSI(CP936) 解码，中文会变成
`鍩轰簬`(基于) 这类乱码。脚本会自动识别并还原（CP936 反编码 → UTF-8 解码），
还原不干净时保持原样，避免二次破坏。

注意：这是 **Agent 侧的真实缺陷**（同一文件它有时读错、有时会自我纠正重读）。
Excel 里给的是还原后的可读文本，原始值仍保留在 `runs/qNN.jsonl` 中可供复核。

关于审批（重要，实测结论）
--------------------------
`codex exec` 非交互模式下审批策略被强制为 never，MCP 工具调用会被拒绝：

  ① 不加处理          → "MCP tool call requires approval, but approval policy is never"
  ② --approve-for-me  → 放行审批门，但转由自动评审（guardian）裁决；评审需额外调一次
                        模型，流断开会 fail-closed：
                        "Automatic approval review failed: stream disconnected before
                         completion" → 仍被拒（本机实测即为此种情况）

因此默认走 ③：`-c mcp_servers.<server>.default_tools_approval_mode="approve"`
—— 只把指定 MCP server 的工具设为自动批准，**沙箱与其余审批策略完全不变**，
不调用评审模型，也不做任何危险绕过。server 名可用 --mcp-server 指定。

用法
----
    python runners/codex_trace_eval.py                     # 跑全部题目（默认读 testset.xlsx）
    python runners/codex_trace_eval.py --only 1,2,3        # 只跑第 1/2/3 题
    python runners/codex_trace_eval.py --preflight         # 探针题：确认取数工具真的跑通了
    python runners/codex_trace_eval.py --questions-xlsx 我的题.xlsx
    python runners/codex_trace_eval.py --approval approve-for-me   # 回到 guardian 评审路径
    python runners/codex_trace_eval.py --approval default  # 不做任何审批处理（仅调试用）
    python runners/codex_trace_eval.py --max-followups 0   # 关闭澄清自动续答（复现原始行为）
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime

try:
    import openpyxl
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
except ImportError:
    sys.exit("缺少依赖：pip install openpyxl")

# ---------------------------------------------------------------------------
# 测试集（12 题）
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
# 测试集读取
# ---------------------------------------------------------------------------
#: 计划模式提示词。Codex 的 Plan 模式在非交互 ``codex exec`` 下**没有入口**——
#: 2026-10-12 实测：``collaboration_mode`` / ``plan_mode`` /
#: ``collaboration_mode_kind`` 全都不是合法配置项（``--strict-config`` 直接报
#: unknown field），``-c tui.collaboration_mode="plan"`` 虽被接受但会话元数据仍记
#: ``collaboration_mode_kind: "default"``，``/plan`` 前缀在 exec 下是普通文本。
#: 所以只能**用提示词要求它先出计划再执行**，行为上接近 plan 模式。
#: 这是模拟，不是真·plan 模式——如实记在 trace 的 ``Plan来源`` 里（值
#: ``prompt_simulated``），报告限制章节也写明。
PLAN_MODE_PREFIX = (
    "【计划模式】请先输出一份完整的执行计划（分步骤、每步说明用什么工具取什么数），"
    "然后**立即按计划逐步执行并给出最终结果**，不要停下来等我确认。"
    "计划要写全，不要省略。\n\n"
)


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
# codex 可执行文件定位
# ---------------------------------------------------------------------------
def resolve_codex() -> str:
    """按优先级定位 codex 可执行文件。

    **原生二进制优先，`.cmd` / `.bat` 垫片只做兜底**——Windows 下 ``subprocess``
    跑垫片会过一层 ``cmd.exe``，而它把 argv 里的**换行当命令分隔符**：

        > argtest.cmd "line1\\nline2\\nline3"
        ARG=[line1]

    实测代价：q06 的多行题面（132 字 / 6 行）只送到第一行「把下面这段合成财务
    摘要转成Markdown表格：」，模型如实回答「你的消息里也还没有附上财务摘要的
    具体内容」——这题的分是作废的，而且**看不出是采集的错**。原生 exe 不经过
    cmd.exe，换行原样保留。DSH 不受影响：它的题面走 HTTP，不经 argv。
    """
    env_bin = os.environ.get("CODEX_BIN")
    if env_bin and os.path.exists(env_bin):
        return env_bin

    # npm 全局包里的原生二进制。必须排在 which() 前面：which("codex.cmd") 会先命中
    # 垫片，把这个兜底变成永不执行。
    for pat in (
        os.path.expanduser(
            "~/AppData/Roaming/npm/node_modules/@openai/codex/node_modules/"
            "@openai/codex-*/vendor/*/bin/codex.exe"
        ),
        os.path.expanduser("~/.npm-global/lib/node_modules/@openai/codex/**/codex"),
        "/usr/local/bin/codex",
        "/opt/homebrew/bin/codex",
    ):
        hits = [h for h in glob.glob(pat, recursive=True)
                if not h.lower().endswith((".cmd", ".bat"))]
        if hits:
            return hits[0]

    for name in ("codex.exe", "codex"):
        p = shutil.which(name)
        if p and not p.lower().endswith((".cmd", ".bat")):
            return p

    p = shutil.which("codex.cmd") or shutil.which("codex")
    if p:
        print(f"⚠ 只找到批处理垫片 {p}：它会吃掉多行题面里的换行。"
              "请设 CODEX_BIN 指向原生 codex.exe 后再跑多行题面。", file=sys.stderr)
        return p

    sys.exit("找不到 codex 可执行文件，请用环境变量 CODEX_BIN 指定绝对路径。")


# ---------------------------------------------------------------------------
# 进程工具
# ---------------------------------------------------------------------------
def kill_tree(pid: int) -> None:
    """杀掉进程及其子进程（Windows 用 taskkill /T）。"""
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=30,
            )
        else:
            os.killpg(os.getpgid(pid), 9)
    except Exception:
        try:
            os.kill(pid, 9)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 非交互模式下的「卡在确认」自救
# ---------------------------------------------------------------------------
# 业务人设要求遇到歧义时先向用户确认（阻塞澄清，给 2~4 个候选）。但
# `codex exec` 是一次性非交互调用，没人回答，于是整题就停在「请选择 1~4」，
# 表现为「任务没跑完」。这里的处理是：识别出最终输出是澄清提问后，在**同一个
# 会话**里用 `codex exec resume <thread_id>` 追加一轮默认答复（选推荐项），
# 让它继续把活干完。全程只有一次对话，符合「每个 query 独立对话」的约束。
CLARIFY_MARKERS = (
    "请选择", "请选一", "选一", "请确认", "请回复", "请告知", "请指示", "请问",
    "请从以下", "从以下方式中", "需要你确认", "需要你先确认", "是否允许",
    "是否需要我", "需要我继续", "你想怎么", "先确认一下", "确认执行方式",
    "请提供", "选好后", "你选一个", "回复序号", "回复对应编号", "回复编号",
    "确认后我",
)
# 「选 1 / 回复 2 / 输入 3」这类编号选项提示（q09「选 2/3 … 选 1/4」即此形态）
#: 「有条件**才**需要」的状语。句内出现它 = 这一句是**交付之后**的可选加料邀请，
#: 不是阻塞式提问（见 ``needs_clarification``）。只收明确的「若需/如需…」形态，
#: 不收「若您/如您」——后者可能是真问题的开头。
CONDITIONAL_HINTS = (
    "若需", "如需", "如有需要", "若有需要", "若还需要", "如还需要",
    "需要的话", "必要时", "如果你需要", "如果您需要", "若您需要", "如您需要",
    "后续如需", "后续若",
)


CLARIFY_RE = re.compile(r"(选|回复|输入|键入)\s*[1-9１-９]")

DEFAULT_REPLY = (
    "按你给出的推荐方案（第 1 项）直接执行，不用再向我确认；"
    "如果某项工具调用失败，请重试并换等价参数继续，最终直接给出完整结果。"
)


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
    return False


#: 「停在计划确认上」的正则版。与 ``dsh_trace_eval.py`` / ``workbuddy_trace_eval.py``
#: 的同名常量同一口径；区别只在触发条件——那两个只认「正文短得不像作答」（≤400 字），
#: 而 Codex 的计划能写到几千字，按长度判必漏（20261027 批 q13=LEG-002 656 字、
#: q25=PRE-001 3091 字、q49=LEG-030 988 字，三格都只交了计划就被当完成打分）。
#: 所以这里多加一条硬判据：**这一格一次取数工具都没调用**（见
#: ``plan_confirmation_stall``）——真报告可能顺口出现"确认后继续"，但它一定取过数。
CLARIFY_PLAN_RE = re.compile(
    r"(创建|生成|拟定|制定|草拟|整理|梳理|列出|输出)[^。！？\n]{0,24}?计划")
CLARIFY_CONFIRM_RE = re.compile(
    r"确认[^。！？\n]{0,12}(后|即|之后|就)[^。！？\n]{0,12}"
    r"(开始|执行|继续|取数|产出|启动|动手|开取|开工)")

#: 命中计划闸门后在同一会话里续的那一句。与澄清提问用的 ``DEFAULT_REPLY`` 分开：
#: 停在计划上时模型等的是"计划批不批"，回一句"按你给出的推荐方案（第 1 项）执行"
#: 它只会再问回来（实测 DSH q06 就是这么被连补两轮的）。
PLAN_CONFIRM_REPLY = (
    "计划已确认，按你给出的计划直接执行，不用再向我确认；"
    "如果某项工具调用失败，请重试并换等价参数继续，最终直接给出完整结果与数据。"
)

#: 「取数类工具」的判据：Codex 底座下取数一律走 MCP（实测成功格里至少一次
#: ``mcp__gildata__*``），只读本地文件/技能的格全是 ``shell``。
RETRIEVAL_TOOL_PREFIXES = ("mcp__",)


def has_retrieval(tool_names) -> bool:
    """这一格有没有真的去取过数（MCP/数据类工具），而不是只读了本地文件。"""
    return any(str(n or "").startswith(RETRIEVAL_TOOL_PREFIXES)
               for n in (tool_names or ()))


def plan_confirmation_stall(text: str, tool_names=()) -> bool:
    """最终输出是不是**停在一份计划上等人确认**，而这一格压根没去取数。

    三条同时成立才认，缺一条都不动：
      ① 正文里有一句「确认…后/就…开始执行·取数」或「…计划」（按句判；带
         「若需/如需」的句子照旧放过，同 :func:`needs_clarification`）；
      ② 这一格**一次取数工具都没调用**——只读了本地文件就交计划，说明活没干；
      ③ 正文确实摆着规划框架（计划/方案/步骤/口径/框架）。

    ②是关键：真报告也可能顺口写"确认后继续跟踪"，但它一定取过数；反过来
    "没取过数 + 摆着计划 + 请你确认"只可能是停在确认上。

    注意扫的是**整篇正文**而不是末尾若干字：Codex 的计划把"请确认"写在开头、
    后面接着列五大步，只扫尾部（同 :func:`needs_clarification` 的做法）会漏（q25）。
    """
    t = (text or "").strip()
    if not t or has_retrieval(tool_names):
        return False
    if not re.search(r"(计划|方案|步骤|口径|框架)", t):
        return False
    for sent in re.split(r"[。；;！!？?\n]", t):
        s = sent.strip()
        if not s:
            continue
        if not (CLARIFY_CONFIRM_RE.search(s) or CLARIFY_PLAN_RE.search(s)):
            continue
        if any(h in s for h in CONDITIONAL_HINTS):
            continue          # 有条件才需要 = 可选邀请，不算停在确认
        return True
    return False




# ---------------------------------------------------------------------------
# 运行单题
# ---------------------------------------------------------------------------
#: 事件流「活性」的采样间隔（秒）。查一次文件大小/修改时间很便宜，2 秒足够细，
#: 又不会在四家并发跑批时把磁盘刷爆。
ACTIVITY_POLL_SECONDS = 2.0


def stream_activity(path: str) -> tuple[int, int]:
    """事件流的活性指纹 ``(字节数, 纳秒级修改时间)``；文件还不存在时返回 ``(-1, -1)``。"""
    try:
        st = os.stat(path)
    except OSError:
        return (-1, -1)
    return (st.st_size, st.st_mtime_ns)


class StreamLiveness:
    """按「事件流还有没有在动」判一次 CLI 调用是**活着**还是**挂住**。

    两道闸，量的是两件不同的事：

    * ``idle_stall``：事件流静默到这么久，且**连一步都没起步** → 判无进展。
      这一条量的是「进程起来了却什么都不做」（CLI 卡在启动、收工后不收口）。
    * ``inflight_stall``：**一步已经起步、还没走完**时改用它封顶。这一条量的是
      「它在干活，只是还没交出下一步的事件」。

    为什么必须有第二道闸：``codex exec --json`` **只在一步走完时才落一条事件**
    （``item.completed``），生成过程本身不流式，也没有任何心跳。实测探针（3000 字
    的小作文，80 秒全程）：``turn.started`` 之后连着 10.5 秒才来第一条
    ``item.completed/reasoning``，此后每步间隔约 3~10 秒——即**一次生成期间完全没有
    输出**，而且那次生成很短的回合本身就花了 10.5 秒。用 60 秒一道闸去切，长的生成
    会被当成挂起剪掉，那是拿误杀换灵敏度。

    「一步」是靠**增量解析事件流**得出的：``item.started`` 记进来，同 id 的
    ``item.completed`` 回来时销掉；``turn.started`` / ``turn.completed`` 夹住整轮。
    解析只读上次读到的那个字节之后的部分。
    """

    def __init__(self, events_path: str, idle_stall: int, inflight_stall: int):
        self.path = events_path
        self.idle_stall = max(0, int(idle_stall or 0))
        self.inflight_stall = max(0, int(inflight_stall or 0))
        self.last_sig = stream_activity(events_path)
        self.last_change = time.time()
        self.quiet = 0.0
        self.offset = 0            # 已解析到事件流的第几个字节
        self.pending: set[str] = set()   # item.started 了还没 item.completed 的条目
        self.in_turn = False       # 一轮已经起步、还没收到 turn.completed

    # -- 事件流增量解析 ---------------------------------------------------
    def _drain(self) -> None:
        """把事件流里**新写出来的完整行**读进来，更新「在途」状态。"""
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return
        if size < self.offset:
            # 文件被截断了（append=False 的新一轮）：重新从头认。
            self.offset = 0
            self.pending.clear()
            self.in_turn = False
        if size <= self.offset:
            return
        with open(self.path, "rb") as fh:
            fh.seek(self.offset)
            chunk = fh.read(size - self.offset)
        cut = chunk.rfind(b"\n")
        if cut < 0:
            return                 # 最后一行还没写完，等下一次采样再读
        self.offset += cut + 1
        for raw in chunk[:cut].split(b"\n"):
            raw = raw.strip()
            if not raw:
                continue
            try:
                ev = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if isinstance(ev, dict):
                self._apply(ev)

    def _apply(self, ev: dict) -> None:
        kind = ev.get("type")
        if kind == "item.started":
            item = ev.get("item") or {}
            if item.get("id"):
                self.pending.add(str(item["id"]))
        elif kind == "item.completed":
            item = ev.get("item") or {}
            self.pending.discard(str(item.get("id") or ""))
        elif kind == "turn.started":
            self.in_turn = True
        elif kind == "turn.completed":
            self.in_turn = False

    # -- 判活 -------------------------------------------------------------
    def note(self) -> None:
        """采样一次；事件流动了就把静默计时归零。"""
        now = time.time()
        sig = stream_activity(self.path)
        if sig != self.last_sig:
            self.last_sig = sig
            self.last_change = now
            self._drain()
        self.quiet = now - self.last_change

    @property
    def inflight(self) -> bool:
        """有没有「已经起步、还没走完」的一步。"""
        return self.in_turn or bool(self.pending)

    def stalled(self) -> bool:
        if not self.idle_stall:
            return False
        if self.inflight:
            return bool(self.inflight_stall) and self.quiet >= self.inflight_stall
        return self.quiet >= self.idle_stall

    def describe(self) -> str:
        """给日志/「错误信息」列用的一句话现场。"""
        what = []
        if self.pending:
            what.append(f"在途条目 {len(self.pending)} 个")
        if self.in_turn:
            what.append("一轮未收口")
        state = ("、".join(what)) if what else "无在途操作"
        return f"事件流静默 {self.quiet:.0f}s（{state}）"


def _wait_for_cli(proc, events_path: str, timeout: int,
                  idle_stall: int = 0, inflight_stall: int = 0) -> dict:
    """等 CLI 退出；``timeout`` / ``idle_stall`` 两道闸各自可关。

    * ``timeout``（秒，0 = 不限）是**固定作答窗口**，2026-10-27 起默认关掉：它既会
      剪掉"慢但还活着"的格子，又拦不住"一直没动静"的格子。
    * ``idle_stall``（秒，0 = 关闭）是**活性**判据；有在途操作时由 ``inflight_stall``
      封顶（见 :class:`StreamLiveness`）。

    返回 ``{"returncode", "timed_out", "stalled", "waited", "why"}``。被判挂住的
    进程按进程树杀掉——子进程还挂在管子上的话 ``proc.wait`` 永远不返回。
    """
    watch = StreamLiveness(events_path, idle_stall, inflight_stall)
    t0 = time.time()
    timed_out = False
    stalled = False
    while True:
        try:
            return {"returncode": proc.wait(timeout=ACTIVITY_POLL_SECONDS),
                    "timed_out": False, "stalled": False,
                    "waited": time.time() - t0, "why": ""}
        except subprocess.TimeoutExpired:
            pass
        watch.note()
        now = time.time()
        if timeout and now - t0 >= timeout:
            timed_out = True
            why = f"用满作答窗口 {timeout}s"
            break
        if watch.stalled():
            stalled = True
            why = watch.describe()
            break
    kill_tree(proc.pid)
    try:
        returncode = proc.wait(timeout=30)
    except Exception:
        returncode = None
    return {"returncode": returncode, "timed_out": timed_out, "stalled": stalled,
            "waited": time.time() - t0, "why": why}


def _exec_codex(cmd: list, workdir: str, env: dict, timeout: int,
                events_path: str, stderr_path: str, append: bool,
                idle_stall: int = 0, inflight_stall: int = 0) -> dict:
    """执行一次 codex 进程；事件流写到 events_path（append=True 时追加）。"""
    mode = "ab" if append else "wb"
    returncode = None
    timed_out = False
    stalled = False
    stall_why = ""
    spawn_error = None
    t0 = time.time()
    try:
        with open(events_path, mode) as fo, open(stderr_path, mode) as fe:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=fo,
                stderr=fe,
                cwd=workdir,
                env=env,
            )
            outcome = _wait_for_cli(proc, events_path, timeout,
                                    idle_stall, inflight_stall)
            returncode = outcome["returncode"]
            timed_out = outcome["timed_out"]
            stalled = outcome["stalled"]
            stall_why = outcome["why"]
    except Exception as exc:  # 启动失败
        spawn_error = f"{type(exc).__name__}: {exc}"
    return {"returncode": returncode, "timed_out": timed_out, "stalled": stalled,
            "stall_why": stall_why,
            "spawn_error": spawn_error, "elapsed": time.time() - t0}


def _toml_value(v) -> str:
    """把 Python 值序列化成 -c 可接受的 TOML 字面量。"""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{" + ", ".join(f"{k} = {_toml_value(x)}" for k, x in v.items()) + "}"
    return json.dumps(str(v), ensure_ascii=False)


# resume 时要用 -c 补回的 profile 段落（mcp_servers 是必须的：取数工具只登记在
# 该 profile 里，不补就完全没有取数工具）
PROFILE_CARRY_KEYS = ("mcp_servers", "features", "agents")

#: 需要相对 $CODEX_HOME 解析成绝对路径的 profile 字段。
#: `[agents.*] config_file = "agents/xxx.toml"` 是相对 profile 所在目录写的，
#: 走 `-p <profile>` 时 codex 自己按 $CODEX_HOME 解析，没问题；但 resume 轮只能用
#: `-c agents.x.config_file="agents/xxx.toml"` 补，codex 会按**进程 CWD**
#: （每题的工作目录 Codex_runs/qNN）解析 → 文件不存在 → 静默丢弃该 agent 角色，
#: 事件流里报 "Ignoring malformed agent role definition"。必须转绝对路径。
PATHLIKE_CONFIG_KEYS = {"config_file"}

#: 网关兼容项：本网关（wire_api = "responses"）不吃请求体里的 `reasoning.summary`。
#: Codex 对支持推理的模型默认会带上它（默认 detailed），网关直接
#: `400 [invalid_params] json: unknown field "summary"` → codex `turn.failed` → exit 1。
#: 表现为"题目批量突发异常退出"，2026-10-14 那批 12 题里废了 10 题。
#: 实测取值矩阵：none ✔ / auto ✔ / concise ✘ / detailed ✘。
#: 取 none 只是关掉推理**摘要**通道，推理本身不受影响（实测仍产出
#: reasoning_output_tokens 与 type=reasoning 事件）。首轮 exec 与 resume 轮都要带——
#: resume 没有 -p，配置全靠 -c 补，漏了续答轮照样 400。
#: 由 `--reasoning-summary` 设值；设为 `off` 表示不加这个覆盖（网关修好后可关掉）。
REASONING_SUMMARY = "none"


def gateway_compat_flags() -> list[str]:
    """返回网关兼容所需的 `-c` 覆盖项；`REASONING_SUMMARY="off"` 时为空。"""
    val = REASONING_SUMMARY.strip()
    if val.lower() == "off":
        return []
    return ["-c", f'model_reasoning_summary="{val}"']


def profile_overrides(profile: str, mcp_server: str = "") -> list[str]:
    """把 profile 里的关键配置转成 `-c k=v`，用于 `codex exec resume`。

    `codex exec resume` 没有 -p/--profile（实测 0.154.0），不补的话续答轮次会退回
    基础 config.toml：gildata MCP 不注册、multi_agent 关闭，等于没法干活。
    这里直接读 profile 文件生成覆盖项，避免把 token 之类硬编码进脚本。
    """
    if not profile:
        return []
    path = os.path.join(codex_home(), f"{profile}.config.toml")
    if not os.path.exists(path):
        return []
    try:
        import tomllib
        with open(path, "rb") as f:
            cfg = tomllib.load(f)
    except Exception as exc:
        print(f"  ! 读取 profile 失败 {path}: {exc}")
        return []

    flags: list[str] = []
    home = codex_home()
    for k in PROFILE_CARRY_KEYS:
        v = cfg.get(k)
        if not isinstance(v, dict):
            continue
        for sub, sv in v.items():
            if isinstance(sv, dict):
                for kk, vv in sv.items():
                    if (kk in PATHLIKE_CONFIG_KEYS and isinstance(vv, str)
                            and vv and not os.path.isabs(vv)):
                        # 相对路径按 $CODEX_HOME 展开，否则 codex 按 CWD 解析会找不到
                        vv = os.path.normpath(os.path.join(home, vv))
                    flags += ["-c", f"{k}.{sub}.{kk}={_toml_value(vv)}"]
            else:
                flags += ["-c", f"{k}.{sub}={_toml_value(sv)}"]
    return flags


def resume_flags_ok(codex_bin: str, flags: list) -> list:
    """检查这些参数 `codex exec resume` 是否支持，返回不支持的项。

    实测 0.154.0：resume 的参数集是 exec 的**子集**，没有 --color / --approve-for-me
    / -C / -p / -s / --add-dir。传了不支持的直接 "unexpected argument" 退出（exit=2），
    续答轮次会静默全废。这里在跑批前先用 --help 对一遍，早点报出来。
    """
    try:
        out = subprocess.run([codex_bin, "exec", "resume", "--help"],
                             capture_output=True, timeout=60)
    except Exception as exc:
        print(f"  ! 无法获取 resume --help（{exc}），跳过参数自检")
        return []
    text = ((out.stdout or b"") + (out.stderr or b"")).decode("utf-8", "replace")
    long_ok = set(re.findall(r"--([a-z][a-z0-9-]+)", text))
    short_ok = set(re.findall(r"(?:^|\s)(-[a-zA-Z]),", text))
    bad = []
    for f in flags:
        if f.startswith("--"):
            if f[2:] not in long_ok:
                bad.append(f)
        elif re.fullmatch(r"-[a-zA-Z]", f) and f not in short_ok:
            bad.append(f)
    return bad


def run_query(
    codex_bin: str,
    idx: int,
    question: str,
    *,
    profile: str,
    approval: str,
    timeout: int,
    run_dir: str,
    base_env: dict,
    mcp_server: str = "gildata",
    max_followups: int = 2,
    reply: str = None,
    plan_mode: bool = False,
    idle_stall: int = 0,
    inflight_stall: int = 0,
) -> dict:
    """跑一道题，返回原始记录（含时间、退出码、事件文件路径）。

    首轮 `codex exec -p <profile>` 起新对话；若最终输出是澄清提问，则用
    `codex exec resume <thread_id>` 在同一对话内追加答复，最多 max_followups 轮。

    ``plan_mode`` 为真时给首轮题面加 ``PLAN_MODE_PREFIX``——只对 Dynamic 题开，
    理由与实现见该常量的注释。

    ``timeout`` 为 0 表示**不限墙钟**；这一格的死活由 ``idle_stall`` 与
    ``inflight_stall`` 两道活性闸判（见 :class:`StreamLiveness`）。
    """
    qid = f"q{idx:02d}"
    workdir = os.path.join(run_dir, qid)
    os.makedirs(workdir, exist_ok=True)

    events_path = os.path.join(run_dir, f"{qid}.jsonl")
    stderr_path = os.path.join(run_dir, f"{qid}.stderr.txt")
    prompt = (PLAN_MODE_PREFIX + question) if plan_mode else question

    approval_flags = []
    if approval == "mcp-auto":
        # 定向放行：只把指定 MCP server 的工具设为自动批准，沙箱与其余审批策略不变。
        # 不走 --approve-for-me 的自动评审——评审要额外调一次模型，评审流断开会
        # fail-closed 拒绝（实测报错：Automatic approval review failed: stream
        # disconnected before completion），导致所有取数被拦。
        approval_flags += ["-c",
                           f'mcp_servers.{mcp_server}.default_tools_approval_mode="approve"']
    elif approval == "approve-for-me":
        approval_flags.append("--approve-for-me")
    elif approval == "bypass":
        # 显式 opt-in；脚本不默认使用，且会被安全策略拦截
        approval_flags.append("--dangerously-bypass-approvals-and-sandbox")

    # `codex exec resume` 的参数集是 exec 的子集（实测 0.154.0）：
    #   没有 --color / --approve-for-me / -C / -p / -s / --add-dir
    # 所以续答轮次必须换一套参数，不能照搬 exec 的。
    resume_approval_flags = []
    if approval == "mcp-auto":
        resume_approval_flags += ["-c",
                                  f'mcp_servers.{mcp_server}.default_tools_approval_mode="approve"']
    elif approval == "bypass":
        resume_approval_flags.append("--dangerously-bypass-approvals-and-sandbox")
    elif approval == "approve-for-me":
        # resume 不支持 --approve-for-me；续答轮次退化为定向放行 MCP，并明确告警，
        # 避免用户以为续答仍走 guardian 评审。
        print(f"[{qid}] ⚠ resume 不支持 --approve-for-me，续答轮次改用 "
              f"mcp_servers.{mcp_server} 定向自动批准")
        resume_approval_flags += ["-c",
                                  f'mcp_servers.{mcp_server}.default_tools_approval_mode="approve"']

    print(f"\n{'=' * 78}\n[{qid}] {question.splitlines()[0][:60]}...")
    print(f"[{qid}] workdir={workdir}  approval={approval}")

    started = datetime.now().astimezone()
    t0 = time.time()
    returncode = None
    timed_out = False
    #: 事件流静默到阈值、连一步都没起步（或一步久到超过在途上限）→ 判无进展收工。
    #: 与 ``timed_out`` 分开记账：前者是「没动静」，后者是「用满了钟表窗口」。
    stalled = False
    stall_why = ""
    spawn_error = None
    thread_id = None
    rounds = 0

    #: 下一轮该说什么、为什么续答（k > 0 时才用得上）。
    why_next = ""
    reply_next = ""
    for k in range(max_followups + 1):
        if k == 0:
            profile_flags = ["-p", profile] if profile else []
            cmd = ([codex_bin, "exec", *profile_flags, "--json", "--color", "never",
                    "--skip-git-repo-check", "-C", workdir]
                   + gateway_compat_flags()
                   + approval_flags + [prompt])
        else:
            if not thread_id:
                break
            print(f"[{qid}] {why_next} → 同一会话内自动续答（第 {k} 轮）")
            # resume 没有 -p/--color，必须去掉 --color 并用 -c 把 profile 配置补回来，
            # 否则 ①直接报 "unexpected argument '--color'" ②丢掉 gildata 数据工具
            cmd = ([codex_bin, "exec", "resume", thread_id, "--json",
                    "--skip-git-repo-check"]
                   + gateway_compat_flags()
                   + profile_overrides(profile, mcp_server)
                   + resume_approval_flags + [reply_next])

        r = _exec_codex(cmd, workdir, base_env, timeout, events_path, stderr_path,
                        append=(k > 0), idle_stall=idle_stall,
                        inflight_stall=inflight_stall)
        rounds += 1
        returncode = r["returncode"]
        timed_out, stalled = r["timed_out"], r["stalled"]
        spawn_error = r["spawn_error"]
        stall_why = r["stall_why"]
        if stalled:
            print(f"[{qid}] ⏱ {r['stall_why']} → 判无进展，按现状收工")

        events, _ = read_jsonl(events_path)
        info = classify_items(events)
        thread_id = info["thread_id"] or thread_id

        if timed_out or stalled or spawn_error or returncode != 0:
            break
        if k >= max_followups:
            break
        tool_names = [tc.get("name") for tc in info["tool_calls"]]
        if plan_confirmation_stall(info["final_output"], tool_names):
            why_next = "检测到最终输出停在「计划待确认」上（且这一格一次数都没取）"
            reply_next = PLAN_CONFIRM_REPLY
        elif needs_clarification(info["final_output"]):
            why_next = "检测到最终输出是澄清提问"
            reply_next = reply or DEFAULT_REPLY
        else:
            break

    elapsed = time.time() - t0
    ended = datetime.now().astimezone()
    print(f"[{qid}] 退出码={returncode} 耗时={elapsed:.1f}s 轮次={rounds}"
          + ("  (超时终止)" if timed_out else "")
          + ("  (无进展终止)" if stalled else ""))

    return {
        "qid": qid,
        "idx": idx,
        "question": question,
        "workdir": workdir,
        "events_path": events_path,
        "stderr_path": stderr_path,
        "started": started,
        "ended": ended,
        "elapsed": elapsed,
        "returncode": returncode,
        "timed_out": timed_out,
        "stalled": stalled,
        "stall_why": stall_why,
        "spawn_error": spawn_error,
        "t0": t0,
        "thread_id": thread_id,
        "rounds": rounds,
        # 本题是否用了「计划模式」提示词注入（非真·plan 模式，见 PLAN_MODE_PREFIX）。
        "plan_mode": plan_mode,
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
    # 各 runner 的名单按「同一份」维护，故同文写入。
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
    # 本地服务启动失败（端口占用或起不来）
    "启动超时", "启动即退出", "eaddrinuse", "address already in use",
)

#: 网关**拒收请求体**（配置/协议不兼容）类特征。与 TRANSIENT_MARKERS 的区别：
#: 这类错误发生在请求层面，轮次根本没跑起来，跟"这题答成什么样"无关，所以
#: 即使事件流里已经有过渡性文本（如 plan 模式的计划正文）也算没跑完，重试安全。
#: 2026-10-14 实测：`400 [invalid_params] json: unknown field "summary"`，题题逐字相同。
#: 已由 `gateway_compat_flags()` 从源头规避，这里是兜底——若网关再改协议，
#: 至少会重试并最终**显形**，而不是静默一次都不重试。
CONFIG_REJECT_MARKERS = (
    "unknown field", "invalid_params", "unexpected argument",
    # 网关拒收含工具结果的请求体（实测只出现在 Claude Code 那条链上，见
    # runners/claude_trace_eval.py 同名名单里的实测记录）。三份名单按「同一份」
    # 维护，故同文写入；对这三个平台不会命中。
    "messages: unexpected role",
)


def _rec_info(rec: dict) -> dict:
    """重读事件流并结构化——重试判定与 build_row 各自解析一次，互不干扰。"""
    events, _ = read_jsonl(rec["events_path"])
    return classify_items(events)


#: codex 自己发的**良性告警**项。它们以 `item.type == "error"` 的形式出现在
#: 事件流里，但每一轮都会发、与本题跑成什么样无关，退出码也是 0：
#:   - Model metadata for `X` not found. Defaulting to fallback metadata...
#:     （网关模型不在 codex 自带的 catalog 里，回退默认元数据）
#:   - Skill descriptions were shortened to fit the skills context budget...
#:     （skill 描述超预算被截断）
#: 旧代码把它们当"顶层 error 项"，于是退出码 0 的正常运行也被 `terminal_error()`
#: 判成错误态，日志里报"以错误态终止"——纯误报。它们仍然要进「错误/告警」列
#: （那是如实披露），只是不参与"是否错误终止"的判定。
BENIGN_ITEM_ERRORS = (
    "model metadata for",
    "skill descriptions were shortened",
)


def _is_benign_error(msg: str) -> bool:
    low = msg.lower()
    return any(m in low for m in BENIGN_ITEM_ERRORS)


def terminal_error(rec: dict) -> str | None:
    """一次运行是否以**错误态**终止；是则返回错误文本（可能为空串），否则 None。

    三类都算：①启动失败（`spawn_error`，如 codex 二进制找不到）；
    ②stdout 流里的顶层 `error` 项（`BENIGN_ITEM_ERRORS` 那几条良性告警除外——
    它们每轮都发、退出码仍是 0，算"有告警"不算"错误终止"）；③退出码非 0。
    取数工具报错是 harness 的真实行为，不算故障。
    """
    if rec.get("spawn_error"):
        return str(rec["spawn_error"])
    parts: list[str] = [str(m) for m in _rec_info(rec).get("errors") or []
                        if m and not _is_benign_error(str(m))]
    if rec.get("returncode") not in (0, None):
        tail = ""
        if os.path.exists(rec.get("stderr_path") or ""):
            with open(rec["stderr_path"], "rb") as f:
                tail = f.read()[-2000:].decode("utf-8", errors="replace")
        parts.append(tail.strip() or f"退出码 {rec['returncode']}")
    if not parts:
        return None
    return " | ".join(parts)


def answer_chars(rec: dict) -> int:
    """本次运行最终回答的字符数。"""
    return len(_rec_info(rec).get("final_output") or "")


def transient_failure(rec: dict) -> str | None:
    """这次运行是否因**网关瞬时故障**作废。是则返回原因串，否则 None。

    四个条件同时成立才重试：

    1. 没有实质回答——有答案的运行即使尾部报错也不重跑，重跑只会把证据抹掉；
       例外是 `CONFIG_REJECT_MARKERS`（网关拒收请求体）：这类错误轮次根本没跑
       起来，已有文本只是过渡产物，重试安全；
    2. 不是超时、也不是「无进展」被切停——两者都是 harness 真实的性能表现，
       重跑一次只是把成本翻倍，还会掩盖一个应当如实记录的结果；
    3. 以错误态终止；
    4. 错误文本命中 `TRANSIENT_MARKERS` 或 `CONFIG_REJECT_MARKERS`。

    不满足第 4 条的错误**不重试**，由调用方打印出来，不会被静默吞掉。
    """
    if rec.get("timed_out") or rec.get("stalled"):
        return None
    err = terminal_error(rec)
    if err is None:
        return None
    low = err.lower()
    if any(m.lower() in low for m in CONFIG_REJECT_MARKERS):
        return err
    if answer_chars(rec) >= MIN_SUBSTANTIVE_CHARS:
        return None
    if not err:
        return "网关返回 error 但未附详情"
    if any(m.lower() in low for m in TRANSIENT_MARKERS):
        return err
    return None


def archive_attempt(run_dir: str, idx: int, attempt: int) -> None:
    """把失败尝试的原始流改名留档，免得重跑把它覆盖掉。"""
    qid = f"q{idx:02d}"
    for ext in (".jsonl", ".stderr.txt"):
        src = os.path.join(run_dir, f"{qid}{ext}")
        if os.path.exists(src):
            try:
                os.replace(src, os.path.join(run_dir, f"{qid}.attempt{attempt}{ext}"))
            except OSError as exc:
                print(f"[{qid}] ! 留档失败尝试 {attempt} 时出错：{exc}")


# ---------------------------------------------------------------------------
# 事件流解析
# ---------------------------------------------------------------------------
def read_jsonl(path: str) -> tuple[list[dict], list[str]]:
    """读 JSONL，返回 (事件列表, 无法解析的行)。"""
    events: list[dict] = []
    bad: list[str] = []
    if not os.path.exists(path):
        return events, bad
    with open(path, "rb") as f:
        text = f.read().decode("utf-8", errors="replace")
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if not line.startswith("{"):
            bad.append(line[:300])
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            bad.append(line[:300])
    return events, bad


# 已知的工具类 item 类型 -> 展示用工具名（None 表示按 item 字段推断）
TOOL_ITEM_TYPES: dict[str, str | None] = {
    "command_execution": "shell",
    "local_shell_call": "shell",
    "mcp_tool_call": None,
    "file_change": "apply_patch",
    "patch_apply": "apply_patch",
    "web_search": "web_search",
    "image_generation": "image_generation",
    "function_call": None,
    "custom_tool_call": None,
    "dynamic_tool_call": None,
}

# 非工具的 item 类型
NON_TOOL_TYPES = {"reasoning", "agent_message", "error", "message", "user_message"}

# ① 从 shell 命令/工具参数里的路径反推 skill：…/skills/<name>/… 或 <name>/SKILL.md
SKILL_PATH_RE = re.compile(r"[\\/]skills[\\/]([^\\/\s\"'<>|]+)")
SKILL_FILE_RE = re.compile(r"([A-Za-z0-9][\w.\-]*)[\\/]SKILL\.md", re.I)
# ② 从 agent 文本里扫 skill 名（kebab-case slug，如 stock-analysis），用于「提及但未加载」的情况
SKILL_NAME_RE = re.compile(r"(?<![A-Za-z0-9])([a-z][a-z0-9]*(?:-[a-z0-9]+){1,60})(?![A-Za-z0-9])")

# 真正会拉起子 Agent 的工具名。注意不能宽泛匹配 "agent"，否则 agent_message 之类
# 的正常 item 会被误判成子 Agent 调用（实测这些 run 里根本没有子 Agent）。
AGENT_TOOL_RE = re.compile(
    r"(spawn_agent|create_agent|delegate|dispatch_agent|subagent|sub_agent"
    r"|task_agent|run_agent|agent_task|new_agent)", re.I)

# codex exec --json 已知的 item 类型；出现集合之外的类型时打印出来，便于发现
# 新版本新增的（例如子 Agent 相关）事件。
KNOWN_ITEM_TYPES = {
    "error", "reasoning", "agent_message", "command_execution", "mcp_tool_call",
    "file_change", "todo_list", "web_search", "patch_apply", "message",
    "user_message", "dynamic_tool_call",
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
# 乱码还原
# ---------------------------------------------------------------------------
# 实测根因：Agent 用 PowerShell `Get-Content` 读取 UTF-8 文件时按 ANSI(CP936)
# 解码，于是「UTF-8 字节被当成 GBK 解码」，产出 鍩轰簬(基于) 这类乱码。
#
# 还原 = 把每个字符按 CP936 编码回字节，再按 UTF-8 解码。
# 难点：CP936 对未定义码位会映射到私有区(PUA, U+E000–U+F8FF)，而 Python 的
# gbk codec 不含该映射（所以直接 .encode('gbk') 会抛错）。这里用 Windows 原生
# MultiByteToWideChar(936) 建出 PUA 反查表，做到无损还原。
_PUA_REV: dict[str, bytes] = {}
# CP936 的 PUA 区段（Microsoft 码表）
_PUA_RANGES = ((0xA140, 0xA7A0), (0xAAA1, 0xAFFE), (0xF8A1, 0xFEFE))


def _build_pua_rev() -> None:
    if _PUA_REV:
        return
    if os.name != "nt":
        return
    try:
        import ctypes

        k32 = ctypes.windll.kernel32
    except Exception:
        return

    def cp936(pair: bytes) -> str:
        n = k32.MultiByteToWideChar(936, 0, pair, len(pair), None, 0)
        if n <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(n)
        k32.MultiByteToWideChar(936, 0, pair, len(pair), buf, n)
        return buf.value

    for lo, hi in _PUA_RANGES:
        for v in range(lo, hi + 1):
            b1, b2 = (v >> 8) & 0xFF, v & 0xFF
            if not (0x40 <= b2 <= 0xFE) or b2 == 0x7F:
                continue
            pair = bytes([b1, b2])
            ch = cp936(pair)
            if len(ch) == 1 and 0xE000 <= ord(ch) <= 0xF8FF:
                _PUA_REV.setdefault(ch, pair)


def looks_mojibake(s: str) -> bool:
    """判断是否疑似「UTF-8 被当 GBK 读」的乱码。"""
    if not s:
        return False
    if "€" in s:                       # € 是 CP936 解 UTF-8 字节的高频产物
        return True
    if any(0xE000 <= ord(c) <= 0xF8FF for c in s):   # PUA
        return True
    rare = sum(1 for c in s
               if 0x3040 <= ord(c) <= 0x30FF      # 日文假名
               or 0x3100 <= ord(c) <= 0x312F      # 注音
               or 0x0400 <= ord(c) <= 0x04FF)     # 西里尔
    return rare >= 3 and rare * 20 > len(s)


def unmojibake(s: str) -> str:
    """把「UTF-8 被当 CP936 读」的乱码还原。还原不干净时原样返回，避免二次破坏。"""
    if not looks_mojibake(s):
        return s
    _build_pua_rev()
    buf = bytearray()
    for ch in s:
        if ch in _PUA_REV:
            buf += _PUA_REV[ch]
        elif ch == "€":
            buf += b"\x80"
        else:
            try:
                buf += ch.encode("gbk")
            except UnicodeEncodeError:
                buf += ch.encode("utf-8")
    try:
        return buf.decode("utf-8")          # 严格解码成功 → 无损还原
    except UnicodeDecodeError:
        pass
    # 宽松解码：CP936 整缓冲区解码时会把少数无法成对的字节替换掉，这部分不可逆。
    # 只有当损坏比例很低(<3%)时才采用，否则原样返回，避免二次破坏。
    soft = buf.decode("utf-8", errors="replace")
    if soft.count("�") * 33 <= len(soft):
        return soft
    return s


def unmojibake_list(items: list[str]) -> list[str]:
    return [unmojibake(x) for x in items]


def classify_items(events: list[dict]) -> dict:
    """把 --json 事件流拆成结构化 trace。"""
    thread_id = None
    usages: list[dict] = []
    items: dict[str, dict] = {}
    top_errors: list[str] = []

    for ev in events:
        etype = ev.get("type")
        if etype == "thread.started":
            thread_id = ev.get("thread_id") or thread_id
        elif etype == "turn.completed":
            u = ev.get("usage") or {}
            if u:
                usages.append(u)
        elif etype in ("error", "turn.failed"):
            # 顶层错误事件。**旧代码完全不认这两种**（只处理 thread.started /
            # turn.completed / item.*），所以 2026-10-14 那批里网关的
            # `400 [invalid_params] json: unknown field "summary"` 从头到尾没被读出来，
            # terminal_error() 只看到"退出码 1"，错误详情一直是空的——重试判定自然
            # 也永远命不中。这里必须收进来。
            if etype == "error":
                msg = ev.get("message") or ""
            else:
                msg = (ev.get("error") or {}).get("message") or str(ev.get("error") or "")
            if msg:
                top_errors.append(msg)
        elif etype in ("item.started", "item.completed"):
            it = ev.get("item") or {}
            # 键里带上 type：codex 的 item id 会在不同 kind 之间复用（实测 q03 的
            # item_2 同时是 reasoning 和 error），只按 id 去重会把其中一个吃掉。
            iid = (it.get("id") or f"anon_{len(items)}", it.get("type") or "")
            prev = items.get(iid)
            # completed 覆盖 started
            if prev is None or etype == "item.completed":
                items[iid] = it

    # 累加 token
    usage = {
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "cache_write_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_output_tokens": 0,
    }
    for u in usages:
        for k in usage:
            try:
                usage[k] += int(u.get(k) or 0)
            except (TypeError, ValueError):
                pass
    usage["total_tokens"] = (
        usage["input_tokens"]
        + usage["cache_write_input_tokens"]
        + usage["output_tokens"]
    )

    tool_calls: list[dict] = []
    final_output = ""
    errors: list[str] = []
    #: 过程轨迹：推理全文与计划项。原先 reasoning 落在 NON_TOOL_TYPES 里被整条
    #: 跳过，只留了个类型名；实际 stdout 里 text 是完整的，直接收下来即可。
    reasoning: list[dict] = []
    todo_items: list[dict] = []

    for it in items.values():
        itype = it.get("type") or ""
        if itype == "error":
            msg = it.get("message") or ""
            if msg:
                errors.append(msg)
            continue
        if itype == "agent_message":
            txt = it.get("text") or ""
            if txt:
                final_output = txt  # 取最后一条
            continue
        if itype == "reasoning":
            txt = it.get("text") or ""
            if txt.strip():
                reasoning.append({"step": "", "text": txt})
            continue
        if itype == "todo_list":
            for ti in it.get("items") or it.get("todos") or []:
                if isinstance(ti, dict):
                    done = ti.get("completed")
                    status = "completed" if done else str(ti.get("status") or "")
                    todo_items.append({
                        "content": str(ti.get("text") or ti.get("content") or ""),
                        "status": status,
                    })
                else:
                    todo_items.append({"content": str(ti), "status": ""})
            continue
        if itype in NON_TOOL_TYPES:
            continue

        # 判定是否工具调用
        is_tool = itype in TOOL_ITEM_TYPES or (
            ("tool" in it and ("server" in it or "arguments" in it))
            or ("name" in it and "arguments" in it)
        )
        if not is_tool:
            continue

        if itype == "mcp_tool_call" or ("server" in it and "tool" in it):
            name = f"mcp__{it.get('server', '?')}__{it.get('tool', '?')}"
        elif it.get("name"):
            name = str(it["name"])
        else:
            name = TOOL_ITEM_TYPES.get(itype) or itype

        args = (
            it.get("arguments")
            if it.get("arguments") is not None
            else it.get("command") or it.get("action") or it.get("input") or it.get("query")
        )
        result = (
            it.get("result")
            if it.get("result") is not None
            else it.get("aggregated_output")
            if it.get("aggregated_output") is not None
            else it.get("output")
        )
        err = it.get("error")
        if not err and isinstance(result, dict) and result.get("message") and it.get("status") == "failed":
            err = result.get("message")

        tool_calls.append(
            {
                "name": name,
                "args": _jsonify(args),
                "result": _jsonify(result),
                "error": _jsonify(err),
                "status": str(it.get("status") or ""),
                "item_type": itype,
            }
        )

    top_errors.extend(errors)

    return {
        "thread_id": thread_id,
        "usage": usage,
        "turn_count": len(usages),
        "tool_calls": tool_calls,
        "final_output": final_output,
        "errors": top_errors,
        "item_types": [it.get("type") for it in items.values()],
        "reasoning": reasoning,
        "todo_items": todo_items,
    }


def extract_skills(events: list[dict], tool_calls: list[dict]) -> list[str]:
    """提取「真正被调用」的 skill 名。

    判定依据只有两条硬证据：
      ① 事件流里出现显式字段 skill_name / skill_id / skill_scope；
      ② 工具调用参数里出现读 skills 目录的路径（…/skills/<name>/… 或 <name>/SKILL.md）。
    仅被正文提到的 skill 不算「调用」，走 extract_mentioned_skills 单列。
    """
    found: list[str] = []

    def add(v):
        s = str(v).strip().strip("`'\"")
        if s and s not in found:
            found.append(s)

    for path, val in walk(events):
        key = path.rsplit("/", 1)[-1].lower()
        if key in ("skill_name", "skill_id", "skill_scope") and isinstance(val, str):
            add(val)

    for tc in tool_calls:
        args = tc.get("args") or ""
        for m in SKILL_PATH_RE.finditer(args):
            add(m.group(1))
        for m in SKILL_FILE_RE.finditer(args):
            add(m.group(1))

    return found


def extract_mentioned_skills(events: list[dict]) -> list[str]:
    """从 agent 正文/推理里扫出被「提到」的 kebab-case skill 名。

    这些不代表真的加载执行了该 skill（实测 q04/q07/q08/q12 只是把候选技能列给
    用户选，并未执行），所以单独一列，避免和「调用 Skill 名」混淆。
    """
    found: list[str] = []
    for ev in events:
        item = ev.get("item") or {}
        if item.get("type") in ("agent_message", "reasoning"):
            for m in SKILL_NAME_RE.findall(item.get("text") or ""):
                n = m.strip("-").lower()
                if n and n not in found:
                    found.append(n)
    return found


def extract_subagents(events: list[dict], tool_calls: list[dict]) -> tuple[list[str], list[str], int]:
    """提取子 Agent 的输入/输出，以及子 Agent 计数。

    只有确证发生了「派生/委派子 Agent」才会填这一列：即出现 AGENT_TOOL_RE 命中的
    工具调用，或事件里带 subagent_input/output 这类显式字段。没有就直接留空——
    实测这批 run 的主 Agent 全程没派子 Agent（配置里有 data_executor，但没用上），
    早期版本把主会话自己的 user/assistant 消息填进来是错的。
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

    for path, val in walk(events):
        key = path.rsplit("/", 1)[-1].lower()
        if key in ("subagent_input", "agent_input") and val:
            count += 1
            ins.append(_jsonify(val))
        elif key in ("subagent_output", "agent_output") and val:
            count += 1
            outs.append(_jsonify(val))

    return (ins, outs, count) if count else ([], [], 0)


def subagent_totals(items: list[dict]) -> dict:
    """子 Agent 的数值汇总，供汇总表的 Token / 工具 / 耗时列。

    ``usage`` 取自子 rollout 的 thread 累计（``parse_rollout`` 已按此口径取值），
    不是末次单次调用——两者差一个数量级。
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
        seconds += float(it.get("seconds") or 0.0)
    return {"tokens": tokens, "tool_calls": tool_calls, "seconds": seconds}


# ---------------------------------------------------------------------------
# 过程轨迹抽取（思考 / 计划 / 审批）
# ---------------------------------------------------------------------------
# 汇总表只放摘要（块数、字符数、项数），全文落 PROCESS_SHEET。三个平台各自
# 归一化成同一套 process block：{"kind", "seq", "step", "text", "status"}。

PLAN_TOOL_RE = re.compile(r"(^|[_\-. ])(plan|todo|task_list|update_plan)([_\-.]|$)", re.I)


def extract_plan(tool_calls: list[dict], todo_items: list[dict]) -> dict:
    """归一化「计划」产物。

    优先用 ``todo_list`` item（结构化、带状态）；没有就退回 plan 类工具调用的
    参数原文。都没有就是没有——source="none"，不猜。
    """
    if todo_items:
        return {"source": "codex_todo_list", "has_plan": True,
                "items": todo_items, "snapshots": 1}
    hits = [tc for tc in tool_calls if PLAN_TOOL_RE.search(tc.get("name") or "")]
    if hits:
        return {"source": "codex_tool_call", "has_plan": True,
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
# 从 session rollout 文件补充信息（skill / 子代理 / 累计 token）
# ---------------------------------------------------------------------------
def codex_home() -> str:
    return os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")


def find_rollout(thread_id: str) -> str | None:
    if not thread_id:
        return None
    pat = os.path.join(codex_home(), "sessions", "**", f"rollout-*{thread_id}*.jsonl")
    hits = glob.glob(pat, recursive=True)
    return hits[0] if hits else None


def observed_model(thread_id: str) -> str:
    """本次实际跑在哪个模型上——从 codex 自己的会话库里取，取不到就留空。

    信源是 ``~/.codex/state_5.sqlite`` 的 ``threads`` 表：``model`` 与
    ``model_provider`` 是 codex 落库时写下的、本次会话真正路由到的模型。这是**唯一
    权威来源**——rollout jsonl 与 ``codex exec --json`` 的事件流里都**没有**模型字段
    （实测：jsonl 第二条 item 只有一句 ``Model metadata for 'xxx' not found`` 的旁证，
    不是字段）。

    只读打开（``mode=ro``），库/表/列缺失一律优雅退化空串——**刻意不回退到
    ``config.HARNESS_DEFAULT_MODEL``**：那是「配置声明要跑什么」，写进「模型」列
    等于把声明伪装成观测，``_control_conditions()`` 的一致性核对就永远报不出来。
    """
    if not thread_id:
        return ""
    path = os.path.join(codex_home(), "state_5.sqlite")
    if not os.path.exists(path):
        return ""
    uri = "file:" + path.replace("\\", "/") + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        return ""
    try:
        row = conn.execute(
            "SELECT model FROM threads WHERE id = ?", (thread_id,)
        ).fetchone()
    except sqlite3.Error:
        return ""
    finally:
        conn.close()
    return str(row[0]).strip() if row and row[0] else ""


def _rollout_meta(path: str) -> dict:
    """读 rollout 第一行的 session_meta payload。"""
    try:
        with open(path, "rb") as f:
            first = f.readline().decode("utf-8", errors="replace")
        meta = json.loads(first)
    except Exception:
        return {}
    payload = meta.get("payload") or {}
    return payload if isinstance(payload, dict) else {}


def _parse_ts(ts: str):
    """rollout 里的 ISO 时间戳 → datetime；不合法返回 None。"""
    if not isinstance(ts, str) or not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _rollout_seconds(path: str) -> float | None:
    """rollout 首末事件的时间差（秒）。取不到返回 None——**不猜**。"""
    first = last = None
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    ts = json.loads(line).get("timestamp")
                except ValueError:
                    continue
                parsed = _parse_ts(ts)
                if parsed is None:
                    continue
                first = first or parsed
                last = parsed
    except OSError:
        return None
    if first is None or last is None:
        return None
    return (last - first).total_seconds()


def is_guardian_rollout(meta: dict) -> bool:
    """是否是 codex 内部的审批「评审」会话，而非业务子 Agent。

    实测：codex 的审批评审会另起一个会话，thread_source=guardian_review /
    subagent，source={"subagent":{"other":"guardian"}}。它属于审批基础设施，
    不能算「子 Agent 调用」。
    """
    if "guardian" in str(meta.get("thread_source") or "").lower():
        return True
    src = meta.get("source")
    if isinstance(src, dict):
        sub = src.get("subagent")
        if isinstance(sub, dict) and "guardian" in json.dumps(sub, ensure_ascii=False).lower():
            return True
    return False


def find_child_rollouts(parent_thread_id: str, t0: float, t1: float) -> list[tuple]:
    """找**确证**属于本次运行父会话的业务子会话 rollout。

    判定必须靠 session_meta 里对父 thread 的显式引用；并且排除 guardian 审批评审
    会话（否则每次工具审批都会被误算成一次子 Agent 调用）。返回 [(路径, meta)]。
    """
    if not parent_thread_id:
        return []
    out: list[tuple] = []
    parent_keys = ("parent_thread_id", "parent_id", "parent_session_id",
                   "forked_from_thread_id", "source_thread_id", "parent_conversation_id")
    pat = os.path.join(codex_home(), "sessions", "**", "rollout-*.jsonl")
    for p in glob.glob(pat, recursive=True):
        try:
            if not (t0 - 5 <= os.path.getmtime(p) <= t1 + 60):
                continue
            if parent_thread_id in os.path.basename(p):
                continue
        except OSError:
            continue
        meta = _rollout_meta(p)
        if not meta:
            continue
        if not any(meta.get(k) == parent_thread_id for k in parent_keys):
            continue
        if is_guardian_rollout(meta):
            continue
        out.append((p, meta))
    return out


def collect_subagents(thread_id: str, t0: float, t1: float) -> list[dict]:
    """把一个父 thread 的业务子会话收成结构化列表（含 token / 工具 / skill）。

    提取逻辑只此一份：``build_row`` 和离线回填都调它，避免两处漂移。

    ``t1`` 只用来卡 rollout 文件的 mtime。判定本身靠 session_meta 里对父 thread 的
    显式引用，而 thread id 每次运行唯一，所以窗口放宽不会张冠李戴——回填时给足
    余量比卡死更安全。
    """
    items: list[dict] = []
    for child_path, cmeta in find_child_rollouts(thread_id, t0, t1):
        cinfo = parse_rollout(child_path, want_messages=True)
        tag = cmeta.get("thread_source") or "subagent"
        src = cmeta.get("source")
        src = src.get("subagent") if isinstance(src, dict) else None
        nick = ((src or {}).get("thread_spawn") or {}).get("agent_nickname") or ""
        short = os.path.basename(child_path)
        items.append({
            "key": str(cmeta.get("id") or short),
            # rollout 文件名。key 用的是 thread id（更稳），但「子Agent输入/输出」
            # 两列的文本一直是文件名，别改口径。
            "file": short,
            "label": str(nick or tag),
            "status": tag,
            "seconds": _rollout_seconds(child_path),
            "usage": cinfo.get("usage") or {},
            "tool_calls": cinfo.get("tool_calls") or [],
            "skills": cinfo.get("skills") or [],
            "final_output": "\n".join(t for role, t in cinfo["messages"]
                                      if role == "assistant")[-4000:],
            # 子 Agent 的思考链路（同主会话口径）。
            "reasoning": cinfo.get("reasoning") or [],
            "reasoning_chars": sum(
                len(b.get("text") or "") for b in (cinfo.get("reasoning") or [])
            ),
            # 「子Agent输入/输出」两列的消息文本，由 build_row 拼进汇总。
            "inputs": list(cinfo.get("sub_inputs") or [])[:3],
            "outputs": list(cinfo.get("sub_outputs") or [])[-3:],
        })
    return items


def parse_rollout(path: str, want_messages: bool = False) -> dict:
    """解析 rollout，提取消息、skill、子代理线索、累计 token。

    want_messages=False 时不收集 user/assistant 消息——主会话 rollout 里那些消息
    是主 Agent 自己的，不是子 Agent 的输入输出，混进「子Agent输入/输出」列是错的。
    只有确证的子会话 rollout 才用 want_messages=True 取它的消息。
    """
    events, _ = read_jsonl(path)
    res = {
        "messages": [],       # [(role, text)]
        "skills": [],
        "sub_inputs": [],
        "sub_outputs": [],
        "usage": None,
        "tool_calls": [],     # 该会话的工具调用（name/args/result/status）
        #: 该会话的推理全文（主/子会话同口径）。子 Agent 靠它才有思考链路。
        "reasoning": [],
    }
    by_call_id: dict[str, dict] = {}

    for ev in events:
        payload = ev.get("payload") or {}
        etype = ev.get("type")

        if (want_messages and etype == "response_item"
                and payload.get("type") == "message"):
            role = payload.get("role")
            texts = []
            for c in payload.get("content") or []:
                if isinstance(c, dict):
                    t = c.get("text") or c.get("input_text") or c.get("output_text")
                    if t:
                        texts.append(str(t))
            if texts:
                res["messages"].append((role or "?", "\n".join(texts)))

        # 子会话的工具调用。主会话走 stdout 流的 classify_items，子会话只有
        # rollout 文件，所以在这里按 response_item 自己配对。
        if etype == "response_item":
            ptype = payload.get("type")
            if ptype in ("function_call", "custom_tool_call", "local_shell_call"):
                cid = str(payload.get("call_id") or payload.get("id") or "")
                call = {
                    "name": str(payload.get("name") or ptype),
                    "args": _jsonify(payload.get("arguments")
                                     if payload.get("arguments") is not None
                                     else payload.get("input")),
                    "result": "", "error": "", "status": "completed",
                }
                by_call_id[cid] = call
                res["tool_calls"].append(call)
            elif ptype in ("function_call_output", "custom_tool_call_output",
                           "local_shell_call_output"):
                call = by_call_id.get(str(payload.get("call_id") or ""))
                if call is not None:
                    call["result"] = _jsonify(payload.get("output"))

        # token 用量
        if etype in ("token_usage_record", "event_msg"):
            for p, v in walk(ev):
                if p.rsplit("/", 1)[-1] in ("total_token_usage", "token_usage"):
                    if isinstance(v, dict) and "input_tokens" in v:
                        res["usage"] = v

    for p, v in walk(events):
        key = p.rsplit("/", 1)[-1].lower()
        if key in ("skill_name", "skill_id") and isinstance(v, str) and v.strip():
            if v not in res["skills"]:
                res["skills"].append(v)
        elif key in ("delegated_subagent", "subagent") and v:
            res["sub_outputs"].append(_jsonify(v))

    # 子会话的思考链路。主会话走 `classify_items`（那里有 `reasoning`），但子会话
    # 是从 rollout 文件走本函数，之前**没有**解析 reasoning item——于是子 Agent
    # 想过什么完全丢失。用户第 1 项要求「任何模型输出都完整记录」，这里按主会话
    # 同款口径补上：item.type == "reasoning" 取 text，按 id 去重（同一条 item 可能
    # 在多个事件里重复出现）。
    if want_messages:
        seen_reasoning: set[str] = set()
        for ev in events:
            for it in walk(ev):
                if not isinstance(it, dict) or it.get("type") != "reasoning":
                    continue
                ident = str(it.get("id") or "")
                if ident and ident in seen_reasoning:
                    continue
                if ident:
                    seen_reasoning.add(ident)
                text = it.get("text") or ""
                if text.strip():
                    res["reasoning"].append({"step": "", "text": text})

    if want_messages:
        for role, text in res["messages"]:
            if role == "user":
                res["sub_inputs"].append(text)
            elif role == "assistant":
                res["sub_outputs"].append(text)

    return res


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
        # 跳过 codex 自身产生的目录
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", ".codex")]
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
# Excel 输出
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
    # 子 Agent 的量（后加）。输入/输出两列是消息文本，这几列才是 token/工具的
    # 数值口径——不给数值的话，效率预算只算父会话，用并行子 Agent 的平台会显得更省。
    ("子AgentToken", 11),
    ("子Agent工具调用数", 12),
    ("子AgentSkill", 26),
    ("子Agent耗时(秒)", 13),
    # 实跑模型（后加）。**观测值**：取自 codex 自己的 ``~/.codex/state_5.sqlite``
    # （``threads.model``），按本题 ``thread_id`` 查——rollout/jsonl 里没有模型字段，
    # 这是唯一权威来源。取不到就留空（`observed_model`），绝不回填配置值冒充观测值。
    ("模型", 26),
]

#: 过程轨迹明细表。思考全文/计划快照/审批各占一行，不塞进汇总，避免长文本
#: 把汇总撑到没法扫读。
PROCESS_SHEET = "思考与计划"
PROCESS_COLUMNS = [("序号", 6), ("问题序号", 9), ("类型", 10), ("序", 6),
                   ("步骤", 12), ("内容", 100), ("状态", 12)]

#: 子 Agent 明细表。每个子 rollout 一行。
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
#: 历史批次里 q50（控制字符）与 q66（孤立代理项）就是这么整格报废的，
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


def write_excel(rows: list[dict], path: str) -> None:
    wb = Workbook()

    # ---------------- sheet 1: 汇总 ----------------
    ws = wb.active
    ws.title = "汇总"
    for c, (title, width) in enumerate(COLUMNS, start=1):
        cell = ws.cell(row=1, column=c, value=title)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER
        ws.column_dimensions[get_column_letter(c)].width = width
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
    for c, (title, width) in enumerate(detail_cols, start=1):
        cell = ws2.cell(row=1, column=c, value=title)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER
        ws2.column_dimensions[get_column_letter(c)].width = width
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
    for c, (title, width) in enumerate(PROCESS_COLUMNS, start=1):
        cell = ws4.cell(row=1, column=c, value=title)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER
        ws4.column_dimensions[get_column_letter(c)].width = width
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
    # 每个子 rollout 一行。归属靠 session_meta 里的 parent_thread_id。
    ws5 = wb.create_sheet(SUBAGENT_SHEET)
    for c, (title, width) in enumerate(SUBAGENT_COLUMNS, start=1):
        cell = ws5.cell(row=1, column=c, value=title)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER
        ws5.column_dimensions[get_column_letter(c)].width = width
    ws5.freeze_panes = "C2"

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
    # 数据已经在 row["_subagents"][*]["tool_calls"] 里（parse_rollout 按 call_id
    # 配对，与主会话 classify_items 同一口径），这张表只是把它落盘——之前只写了
    # len() 和工具名，逐次 I/O 丢了。
    ws6 = wb.create_sheet(SUBAGENT_TOOL_SHEET)
    for c, (title, width) in enumerate(SUBAGENT_TOOL_COLUMNS, start=1):
        cell = ws6.cell(row=1, column=c, value=title)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER
        ws6.column_dimensions[get_column_letter(c)].width = width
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
                 ("解析失败行", 40), ("stderr 摘要", 70), ("rollout 文件", 50)]
    for c, (title, width) in enumerate(diag_cols, start=1):
        cell = ws3.cell(row=1, column=c, value=title)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER
        ws3.column_dimensions[get_column_letter(c)].width = width
    for r, row in enumerate(rows, start=2):
        vals = [
            row["序号"],
            row["问题"][:200],
            json.dumps(row.get("_histogram", {}), ensure_ascii=False),
            "\n".join(row.get("_bad_lines", []))[:2000],
            row.get("_stderr", "")[:3000],
            row.get("_rollout", ""),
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
    events, bad_lines = read_jsonl(rec["events_path"])
    info = classify_items(events)

    tool_calls = info["tool_calls"]
    skills = extract_skills(events, tool_calls)
    mentioned = extract_mentioned_skills(events)
    sub_in, sub_out, spawn_hits = extract_subagents(events, tool_calls)

    # 过程轨迹：推理全文 / 计划。Codex 没有审批事件，approvals 恒空。
    reasoning = [{"step": b.get("step") or "", "text": unmojibake(b.get("text") or "")}
                 for b in info.get("reasoning") or []]
    plan = extract_plan(tool_calls, info.get("todo_items") or [])
    process_blocks = build_process_blocks(reasoning, plan, [])

    # 乱码还原：Agent 用 CP936 读 UTF-8 文件会把中文读成 鍩轰簬 这类乱码
    for tc in tool_calls:
        tc["args"] = unmojibake(tc["args"])
        tc["result"] = unmojibake(tc["result"])
        tc["error"] = unmojibake(tc["error"])

    # rollout 补充（主会话 rollout 只取 skill 字段与累计 token，不取消息）
    rollout = find_rollout(info["thread_id"])
    rollout_usage = None
    if rollout:
        rinfo = parse_rollout(rollout, want_messages=False)
        for s in rinfo["skills"]:
            if s not in skills:
                skills.append(s)
        rollout_usage = rinfo["usage"]

    # 子 Agent 会话：必须是 session_meta 里显式指向父 thread 的业务子会话
    # （guardian 审批评审会话已在 find_child_rollouts 里排除）。
    # 这里把子会话的 token / 工具 / skill 一并收下来——它们原先被丢掉，导致效率
    # 预算只算父会话：实测 q09 的子会话消耗是父会话的两倍多。
    sub_items = collect_subagents(info["thread_id"], rec["t0"], time.time())
    for it in sub_items:
        tag, short = it["status"], it["file"]
        sub_in += [f"[子会话 {tag} {short}]\n{x}" for x in it["inputs"]]
        sub_out += [f"[子会话 {tag} {short}]\n{x}" for x in it["outputs"]]

    sub_tot = subagent_totals(sub_items)

    # 正文里提到但并未加载执行的 skill，单独一列，避免与「调用」混淆
    invoked_lower = {s.lower() for s in skills}
    mentioned_only = [s for s in mentioned if s not in invoked_lower]

    # 产物
    artifacts = collect_artifacts(rec["workdir"], rec["t0"], artifact_root, rec["qid"])

    final_output = unmojibake(info["final_output"])
    if artifacts:
        final_output = (final_output or "").rstrip() + "\n\n【产物文件】\n" + "\n".join(
            f"- {p}" for p in artifacts
        )

    usage = info["usage"]
    # turn.completed 的逐轮累加是已实测验证的口径，作为主口径；
    # 仅当事件流没抓到用量时，才回退到 rollout 里的累计值。
    if rollout_usage and usage["input_tokens"] == 0 and usage["output_tokens"] == 0:
        for k in ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
                  "output_tokens", "reasoning_output_tokens"):
            if rollout_usage.get(k) is not None:
                usage[k] = int(rollout_usage[k])
        usage["total_tokens"] = (usage["input_tokens"]
                                 + usage["cache_write_input_tokens"]
                                 + usage["output_tokens"])

    # 审批拦截检测（本次采集最常见的失败模式，单独标出）
    err_msgs = list(info["errors"])
    if rec["spawn_error"]:
        err_msgs.insert(0, rec["spawn_error"])
    if rec.get("attempts", 1) > 1:
        err_msgs.insert(0, f"⚠ 本题经历 {rec['attempts']} 次尝试；"
                           f"前 {rec['attempts'] - 1} 次因网关瞬时故障作废"
                           f"（失败现场留档于 q{rec['idx']:02d}.attempt*.jsonl）")
    denied: list[str] = []
    for tc in tool_calls:
        blob = f"{tc['error']} {tc['result']}"
        if "requires approval" in blob or "approval policy is never" in blob:
            denied.append(tc["name"])
    # 派生类工具调用多于确证的子会话，说明有 spawn 失败或未落 rollout，
    # 记一笔而不是静默按子会话数报。
    if spawn_hits > len(sub_items):
        err_msgs.append(
            f"⚠ 检测到 {spawn_hits} 次派生类工具调用，但只确证 {len(sub_items)} 个子会话 rollout"
        )
    if denied:
        err_msgs.append("⚠ 以下工具因审批策略被拒绝（需 --approve-for-me）："
                        + "、".join(dict.fromkeys(denied)))

    # 状态
    if rec["spawn_error"]:
        status = "启动失败"
    elif rec["timed_out"]:
        status = "超时"
    elif rec.get("stalled"):
        # 无进展 ≠ 超时：超时是「用满了钟表窗口」，无进展是「进程还活着但事件流
        # 不再动、也没有在途条目」。两者分开写是刻意的——报告里前者可以按
        # 「跑得慢」读，后者只能按「卡住了」读（见 ``pipeline._BAD_STATUS_TOKENS``）。
        status = "无进展"
        err_msgs.append(
            f"⏹ 判无进展收工（{rec.get('stall_why') or '事件流静默'}）：进程已按进程树"
            "终止。这一格的时间窗与另外两个平台不可比，用时/轮次类指标按不可信读。")
    elif rec["returncode"] != 0:
        status = f"异常退出({rec['returncode']})"
    elif denied:
        status = "完成(工具被拦)"
    elif needs_clarification(info["final_output"]) or plan_confirmation_stall(
            info["final_output"], [tc["name"] for tc in tool_calls]):
        # 自动续答轮次用尽后仍停在「等你确认」上（提问，或只交了一份计划），
        # 说明这题没跑完。这一档落进 ``metrics._FAIL_TOKENS``，不当有效作答计分。
        status = "未完成(停在确认)"
        if plan_confirmation_stall(info["final_output"],
                                   [tc["name"] for tc in tool_calls]):
            err_msgs.append("⚠ 最终输出仍停在「计划待确认」上，本格一次取数工具都没调用；"
                            "自动续答轮次已用尽，可调大 --max-followups 再跑")
        else:
            err_msgs.append("⚠ 最终输出仍是向用户的澄清提问，自动续答轮次已用尽；"
                            "可调大 --max-followups 或改 --reply 再跑")
    elif info["errors"]:
        status = "完成(有告警)"
    else:
        status = "完成"

    histogram: dict[str, int] = {}
    for ev in events:
        histogram[ev.get("type", "?")] = histogram.get(ev.get("type", "?"), 0) + 1

    stderr_txt = ""
    if os.path.exists(rec["stderr_path"]):
        with open(rec["stderr_path"], "rb") as f:
            stderr_txt = f.read().decode("utf-8", errors="replace").strip()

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
        "调用Skill名": numbered(unmojibake_list(skills)),
        "提及Skill名": numbered(unmojibake_list(mentioned_only)),
        "子Agent输入": numbered(unmojibake_list(sub_in)),
        "子Agent输出": numbered(unmojibake_list(sub_out)),
        "最终输出": final_output,
        "产物文件路径": numbered(artifacts),
        "状态": status,
        "错误信息": numbered(unmojibake_list(err_msgs)),
        "Thread ID": info["thread_id"] or "",
        "轮次": rec.get("rounds", 1),
        "原始事件文件": os.path.abspath(rec["events_path"]),
        "思考块数": len(reasoning),
        "思考字符数": sum(len(b["text"]) for b in reasoning),
        "思考轨迹": "\n\n".join(b["text"] for b in reasoning),
        "Plan来源": (
            f"{plan['source']}+prompt_simulated"
            if rec.get("plan_mode") and plan["source"] != "none"
            else "prompt_simulated" if rec.get("plan_mode") else plan["source"]
        ),
        "Plan项数": len(plan.get("items") or []),
        "Plan快照数": plan.get("snapshots", 0),
        "Plan摘要": plan_summary(plan),
        "审批": "",
        # 子 Agent：计数以确证指向父 thread 的子会话 rollout 为准（guardian 已排除）；
        # 没有就整列留空并让「子Agent数」为 0，而不是填一串 0 让人以为采到了零消耗。
        "子Agent数": len(sub_items),
        "子AgentToken": sub_tot["tokens"]["total"] if sub_items else "",
        "子Agent工具调用数": sub_tot["tool_calls"] if sub_items else "",
        "子AgentSkill": numbered(sorted({s for it in sub_items
                                         for s in (it.get("skills") or [])})) if sub_items else "",
        "子Agent耗时(秒)": (f"{sub_tot['seconds']:.1f}"
                          if sub_items and sub_tot["seconds"] else ""),
        "模型": observed_model(info["thread_id"]),
        "_subagents": sub_items,
        "_tool_calls": tool_calls,
        "_process_blocks": process_blocks,
        "_histogram": histogram,
        "_bad_lines": bad_lines,
        "_stderr": stderr_txt,
        "_rollout": rollout or "",
    }


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main() -> int:
    global REASONING_SUMMARY
    try:  # Windows 控制台默认 GBK，中文/emoji 会炸
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    ap = argparse.ArgumentParser(description="Codex 批量测试集全链路 trace 采集")
    ap.add_argument("-p", "--profile", default="",
                    help="codex profile 名；留空 = 使用 Codex 默认配置")
    ap.add_argument("--approval", default="mcp-auto",
                    choices=["mcp-auto", "approve-for-me", "default", "bypass"],
                    help="审批策略（默认 mcp-auto：只自动批准指定 MCP server 的工具，"
                         "沙箱保持不变）")
    ap.add_argument("--mcp-server", default="gildata",
                    help="mcp-auto 模式下要自动批准的 MCP server 名（默认 gildata）")
    ap.add_argument("--timeout", type=int, default=900,
                    help="单题**固定作答窗口**秒数（0 = 不限墙钟，默认 0）。"
                         "与 eval_suite/core/config.TRACE_TIMEOUT_SECONDS 一致；"
                         "0 时死活由 --idle-stall / --inflight-stall 两道活性闸判")
    ap.add_argument("--idle-stall", type=int, default=0,
                    help="事件流静默多少秒且**连一步都没起步**判「无进展」并切停"
                         "（默认 0 = 关闭；跑批侧由 [trace] idle_stall_seconds 传 60）")
    ap.add_argument("--inflight-stall", type=int, default=0,
                    help="「一步已起步、还没走完」时的静默上限秒数（默认 0 = 不限；"
                         "跑批侧传 600）。codex 的 --json 只在一步走完时落事件、"
                         "生成过程不流式也没有心跳，所以这一档必须比 --idle-stall 宽")
    ap.add_argument("--max-followups", type=int, default=2,
                    help="最终输出是澄清提问时，在同一会话内自动续答的最大轮数（默认 2，0=关闭）")
    ap.add_argument("--reply", default="",
                    help="自动续答时发送的答复（默认：按推荐项 1 直接执行）")
    ap.add_argument("--only", default="", help="只跑指定题号，如 1,2,3")
    ap.add_argument("--reasoning-summary", default=REASONING_SUMMARY,
                    choices=["none", "auto", "concise", "detailed", "off"],
                    help="注入 -c model_reasoning_summary=<v>。本网关（wire_api="
                         "responses）不认请求体里的 reasoning.summary，默认 detailed "
                         "会被 400 拒掉整轮；默认 none 规避。off = 不加该覆盖（网关"
                         "修好后可关掉）。详见 gateway_compat_flags()")
    ap.add_argument("--plan-mode", default="",
                    help="对哪些题开「计划模式」提示词注入。取值：all / none / "
                         "逗号分隔的题号（如 2,4,9）。**Codex 在非交互 exec 下没有真·plan "
                         "模式入口**，这里是提示词模拟；用法见 PLAN_MODE_PREFIX 的注释。"
                         "默认 none")
    ap.add_argument("--questions", default="", help="外部题目 JSON 文件（字符串数组）")
    ap.add_argument("--questions-xlsx", default="",
                    help="外部题目 xlsx，读表头为 query 的列；"
                         "默认自动查找脚本同目录下的 testset.xlsx（历史名 测试集.xlsx 仍兼容）")
    ap.add_argument("--out", default="", help="输出 xlsx 路径")
    ap.add_argument("--run-dir", default="runs", help="运行目录（默认 runs）")
    ap.add_argument("--artifact-dir", default="artifacts", help="产物目录（默认 artifacts）")
    ap.add_argument("--preflight", action="store_true",
                    help="先跑一道探针题验证审批链路是否放行 MCP")
    args = ap.parse_args()

    codex_bin = resolve_codex()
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

    REASONING_SUMMARY = args.reasoning_summary

    run_dir = os.path.join(base, args.run_dir)
    artifact_root = os.path.join(base, args.artifact_dir)
    os.makedirs(run_dir, exist_ok=True)
    os.makedirs(artifact_root, exist_ok=True)

    env = os.environ.copy()
    env.setdefault("CODEX_HOME", codex_home())
    env["PYTHONIOENCODING"] = "utf-8"

    print(f"codex    : {codex_bin}")
    print(f"profile  : {args.profile}")
    print(f"approval : {args.approval}")
    print(f"测试集   : {source}")
    print(f"run_dir  : {run_dir}")
    _compat = gateway_compat_flags()
    print(f"网关兼容 : {_compat[1] if _compat else '（未注入 reasoning-summary 覆盖）'}")

    # 续答参数自检：resume 的参数集是 exec 的子集，传错会静默废掉全部续答轮次
    if args.max_followups > 0:
        used = (["--json", "--skip-git-repo-check"]
                + (["--dangerously-bypass-approvals-and-sandbox"]
                   if args.approval == "bypass" else [])
                + ["-c"])
        bad = resume_flags_ok(codex_bin, used)
        if bad:
            print(f"⚠ `codex exec resume` 不支持这些参数：{' '.join(bad)}"
                  f"\n  续答轮次会失败。请把 --max-followups 设为 0，或改用支持的参数。")
            return 2
        print(f"续答     : 最多 {args.max_followups} 轮（resume 参数自检通过）")

    tasks = [(i, q) for i, q in enumerate(questions, start=1)
             if selected is None or i in selected]

    # 「计划模式」开在哪些题上。pipeline 会按题集的 Direct/Dynamic 传具体题号
    # （Dynamic 开、Direct 不开）；直接跑脚本时可用 all/逗号题号。
    raw_plan = (args.plan_mode or "none").strip().lower()
    if raw_plan in ("", "none", "0", "false"):
        plan_indices: set[int] = set()
    elif raw_plan in ("all", "1", "true"):
        plan_indices = {i for i, _ in tasks}
    else:
        plan_indices = {int(p) for p in re.split(r"[,\s]+", raw_plan) if p.strip().isdigit()}
    if plan_indices:
        print(f"计划模式（提示词模拟）: {sorted(plan_indices)}")

    if args.preflight:
        print("\n=== 预检：验证审批链路 ===")
        rec = run_query(codex_bin, 0, "恒生电子最新股价", profile=args.profile,
                        approval=args.approval,
                        # 预检只是探一次工具链路，不该按「不限墙钟」跑——它没有活性闸
                        # 时也得能自己收口。
                        timeout=min(args.timeout, 420) if args.timeout else 420,
                        run_dir=run_dir, base_env=env, mcp_server=args.mcp_server)
        events, _ = read_jsonl(rec["events_path"])
        info = classify_items(events)
        calls = info["tool_calls"]
        ok = [t for t in calls if t["status"] == "completed" and not t["error"]]
        failed = [t for t in calls if t["status"] == "failed" or t["error"]]

        # 注意：不能只看有没有 "requires approval"。实测 --approve-for-me 会放行审批门，
        # 但随后被自动评审以 "rejected due to unacceptable risk" 拒绝，属于假通过。
        if not ok or failed:
            print("\n❌ 预检失败：取数工具没有成功执行。")
            for t in failed[:3]:
                blob = (t["error"] or t["result"] or "").replace("\n", " ")
                print(f"   - {t['name']} [{t['status']}]: {blob[:220]}")
            print("\n   报 'requires approval'            → 审批门未放行")
            print("   报 'approval review failed'       → guardian 评审断流，用 --approval mcp-auto")
            print("   报 'rejected due to unacceptable' → 同上")
            return 2
        print(f"\n✅ 预检通过：工具调用 {len(calls)} 次（成功 {len(ok)} 次），"
              f"最终输出 {len(info['final_output'])} 字符。")

    rows: list[dict] = []
    for i, q in tasks:
        rec: dict = {}
        for attempt in range(1, MAX_ATTEMPTS + 1):
            rec = run_query(codex_bin, i, q, profile=args.profile, approval=args.approval,
                            timeout=args.timeout, run_dir=run_dir, base_env=env,
                            mcp_server=args.mcp_server,
                            max_followups=args.max_followups,
                            reply=args.reply or None,
                            plan_mode=i in plan_indices,
                            idle_stall=args.idle_stall,
                            inflight_stall=args.inflight_stall)
            rec["attempts"] = attempt
            reason = transient_failure(rec)
            # 网关拒收请求体（配置/协议不兼容）与真·瞬时故障分开报，免得把
            # "脚本该改配置"误读成"网关在抖动"。
            kind = ("网关拒收请求体（配置/协议不兼容）"
                    if reason and any(m.lower() in reason.lower()
                                      for m in CONFIG_REJECT_MARKERS)
                    else "网关瞬时故障")
            if reason is not None and attempt < MAX_ATTEMPTS:
                print(f"[q{i:02d}] ⚠ {kind}（第 {attempt}/{MAX_ATTEMPTS} 次尝试）："
                      f"{reason} → 重跑该题")
                archive_attempt(run_dir, i, attempt)
                continue
            if reason is not None:
                print(f"[q{i:02d}] ⚠ {kind}，{MAX_ATTEMPTS} 次尝试后仍失败：{reason}")
            elif terminal_error(rec) is not None:
                print(f"[q{i:02d}] ! 以错误态终止，但不属瞬时故障，不重试："
                      f"{terminal_error(rec) or '（无详情）'}")
            break
        rows.append(build_row(rec, artifact_root))

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = args.out or os.path.join(base, f"codex_trace_{stamp}.xlsx")
    write_excel(rows, out_path)

    print(f"\n{'=' * 78}")
    print(f"完成 {len(rows)} 题。Excel 已生成：\n  {out_path}")
    print(f"原始事件流：{run_dir}")
    print(f"文件产物  ：{artifact_root}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
