#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
批量测试集 · Claude Code CLI 全链路 Trace 采集脚本
==================================================

`codex_trace_eval.py`（codex CLI 版）与 `dsh_trace_eval.py`（dsh 版）的
**Claude Code 版本**：同一套 12 题、同一套
Excel 列与 sheet（逐字节对齐 `eval_suite/core/config.py` 的 `TRACE_*` 列契约）、同样的
澄清续答 / 瞬时故障重试 / 产物收集 / 乱码还原口径，只把底层执行器换成 Claude Code CLI。

用途
----
对给定的批量测试集（默认 12 题），逐题调用 Claude Code 的非交互模式：

    claude -p "<query>" --output-format stream-json --verbose

**每题都是独立的 claude 会话**（首轮用 `--session-id <uuid4>` 显式钉住会话 id，
不共享上下文），采集一次 query 的完整链路 trace，汇总成 Excel。

采集到的列
----------
序号 / 问题 / 开始时间 / 结束时间 / 总耗时(秒) /
输入Token / 输出Token / 缓存Token(读) / 缓存Token(写) / 推理Token / 总Token /
工具调用数 / 调用工具名 / 工具入参 / 工具返回 /
调用Skill名 / 提及Skill名 / 子Agent输入 / 子Agent输出 /
最终输出 / 产物文件路径 / 状态 / 错误信息 / Thread ID / 轮次 / 原始事件文件

几个容易搞混的列，口径如下（与另两个平台对齐，差异都写在注释里）：

- **输入Token / 缓存Token(读) / 缓存Token(写)**
  Claude Code 的 `usage` 是 **net** 口径：`input_tokens` 只算未命中缓存的输入，
  缓存命中和缓存写入各自单列（`cache_read_input_tokens` /
  `cache_creation_input_tokens`）。这跟 Codex 的 gross 口径（`input_tokens` 里已经
  含命中）相反，所以「总Token」按 **input + cache_read + cache_write + output**
  取——语义与 Codex 的 `input + cache_write + output` 一致，都是「本次会话计费的
  全部 token」。下游 `runlog.fresh_and_cached()` 对两种口径都做了兼容。
- **调用Skill名** vs **提及Skill名**
  「调用」只认硬证据：`Skill` 工具真的被调用（参数里给出 skill 名）、事件流里出现
  `attributionSkill` / `skill_name` 字段，或工具参数里出现 `…/skills/<name>/…`、
  `<name>/SKILL.md` 路径。「提及」是从 agent 正文里扫出的 skill 名——只是把
  候选技能列给用户挑、并没执行时，只进「提及」列。
- **子Agent输入/输出**
  只有确证派生了业务子 Agent 才填：`Task`/`Agent` 工具真的被调用且拿到 `agentId`
  （Claude Code 的 `AgentOutput` 带 prompt / usage / toolStats / status），或事件流
  里出现 `parent_tool_use_id` 非空的旁支消息。**派生 ≠ 确证**：只发出派生类工具
  调用却没拿到 agentId 的，记一笔告警，不折算成子 Agent。
- **轮次**
  见下面「非交互下的澄清死锁」。统计的是**脚本实际发出的 CLI 轮次**
  （首轮 + 自动续答轮），不是模型自己的 turn 数（那个进「诊断」表）。

产物处理
--------
每题在独立工作目录 `claude_runs/qNN/` 中执行；执行结束后把该目录下**新增/修改的
文件**复制到 `claude_artifacts/qNN/`，并把绝对路径追加进「最终输出」列。

输出
----
- `claude_trace_<时间戳>.xlsx`    汇总表（「汇总」「工具调用明细」「思考与计划」
                                  「子Agent明细」「子Agent工具调用明细」「诊断」）
- `claude_runs/qNN.jsonl`         每题原始 stream-json 事件流（用于校准/复核）
- `claude_runs/qNN.stderr.txt`    每题 stderr
- `claude_artifacts/qNN/`         每题文件产物

测试集来源（优先级从高到低）
----------------------------
1. `--questions <json>`      外部 JSON 字符串数组
2. `--questions-xlsx <xlsx>` 外部 xlsx，取表头为 query 的列
3. 脚本同目录下的 `testset.xlsx`（自动查找；历史名 `测试集.xlsx` 仍兼容）
4. 内置 12 题

非交互下的澄清死锁（实测问题）
------------------------------
Claude Code 在非交互模式下遇到歧义会走 `AskUserQuestion` 工具（与 DSH 的
`ask_user_question` 同源问题）：没有应答者，于是整题停在「选哪个？」，表现为
**任务没跑完**。处理方式：识别出最终输出是澄清提问（或事件流里出现过
`AskUserQuestion`）后，在**同一个会话**里追加一轮默认答复——

    claude -p "按推荐方案直接执行" --resume <session_id> --output-format stream-json

最多 `--max-followups` 轮（默认 2）。全程只有一次对话，符合「每个 query 独立
对话」的约束。`--resume` 沿用同一会话的上下文与工具配置（MCP server 由 Claude Code
自己的配置注册，脚本只用 `--allowedTools mcp__<server>` 定向放行，**不重写
`--mcp-config`**），续答轮不需要重放；脚本仍把模型钉子 / `--add-dir` 等控制条件
一并带上，免得续答轮悄悄换了个跑法。

若续答轮次用尽后仍在提问，状态标为 `未完成(停在确认)`，便于筛选。

乱码还原（实测根因）
--------------------
Agent 用 PowerShell `Get-Content` 读 UTF-8 文件时按 ANSI(CP936) 解码，中文会变成
`鍩轰簬(基于)` 这类乱码。脚本会自动识别并还原（CP936 反编码 → UTF-8 解码），
还原不干净时保持原样，避免二次破坏。

注意：这是 **Agent 侧的真实缺陷**（同一文件它有时读错、有时会自我纠正重读）。
Excel 里给的是还原后的可读文本，原始值仍保留在 `claude_runs/qNN.jsonl` 中可供复核。

关于审批（重要）
----------------
Claude Code 非交互（`-p`）下没有交互方回答权限询问，**任何「需要询问」的工具调用
都会被当场拒绝**——实测报文是
`Claude requested permissions to use <tool>, but you haven't granted it yet.`。
所以默认走「定向放行」：

    --permission-mode auto --allowedTools mcp__<server> --permission-prompts none

即只把指定 MCP server 的工具列进允许清单，其余审批策略不动，也不启用
`--dangerously-skip-permissions`。`--permission-prompts none` 让「本来要问」的调用
立刻被拒（而不是挂起等一个不存在的应答者——DSH 那边实测会一直排队）。

被拒的调用会如实记进「错误信息」列，并让状态变成「完成(工具被拦)」。
`result` 事件的 `permission_denials` 是权威清单，事件流里的
「haven't granted it yet」报文是兜底。

`--approval bypass` 改用 `--permission-mode bypassPermissions`
（+ `--dangerously-skip-permissions`）；这是显式 opt-in，脚本默认不使用。

**2026-10-27 起跑批侧显式传 `--approval bypass`**（`[trace] claude_approval`）。
原因是实测 `auto` 模式并不等于「只放行 MCP 工具」：它对**没进允许清单**的工具要调
安全分类器，而那个分类器跑在被人为 pin 住的模型上，本机实测不可用，于是 `Task` /
`Agent` 这类子 Agent 工具**一律当场被拒**，报文是

    permission_denied {"tool_name":"Agent","decision_reason_type":"classifier",
                       "decision_reason":"Classifier unavailable"}

20261026-235120 的 q01 里连着 9 次 permission_denied，`result` 以 `is_error=true`
收尾，整个作答窗口都烧在「申请 → 被拒 → 换条路 → 再被拒」上。评测要量的是 harness
的能力，不是本机审批链路的可用性，所以跑批侧放开；实际生效的策略照旧写进「诊断」表。

关于「没反应才算失败」（`--idle-stall` / `--inflight-stall`）
-----------------------------------------------------------
`--timeout 0`（默认）表示**不限墙钟**。一格的死活改由两道活性闸判：

* `--idle-stall N`：事件流静默 N 秒且**没有在途操作** → 判无进展，按进程树切停，
  状态写「无进展」。N 由跑批侧传 60。
* `--inflight-stall N`：有在途操作（工具已发出、结果未回；或会话压缩中）时静默是
  **预期行为**，改用这个上限封顶（跑批侧传 900）。没有这道闸，60 秒会把实测正常的
  长静默当成挂起剪掉——20261018 全批成功的运行里最长的一次是会话压缩静默 247.6 秒，
  另有一次 Bash 工具调用静默 118.4 秒。

「在途」由**增量解析** `qNN.jsonl` 得出（`tool_use` 记入、`tool_result` 销掉、
`SessionStart:compact` 这对 hook 夹住压缩期），不是靠猜，也不额外开 IPC。

关于实跑模型（观测值，不是配置声明值）
--------------------------------------
「模型」列取的是**服务端在响应里回报的模型**，两个信源按优先级取：

1. `assistant` 消息的 `message.model`（API 响应里的 model 字段，服务端真正路由到的
   那个名字，最权威）；
2. `result` 事件的 `modelUsage` 键（**请求侧**的名字，只在 ① 取不到时兜底）。

两处都取不到就留空——**绝不回填 `--model` / settings.json 里的配置声明值**，
否则「配置声明」会被伪装成「观测」，控制条件的一致性核对就永远报不出来。
实测这两处确实会与请求的模型名不同（例：请求 `deepseek-v4.1-flash-huoshan`、
响应回报 `deepseek-v4-1-flash-260910`），所以这条区分是有实际后果的。

关于「计划模式」（与 codex 版的差异）
------------------------------------
Codex 在非交互 `exec` 下**没有**真·plan 模式入口，只能用提示词模拟。Claude Code
**有**真入口（`--permission-mode plan`），但那份计划要靠 `ExitPlanMode` 的审批
才能放行执行，而本脚本一律走非交互审批（默认 `--permission-prompts none`），
退出 plan 模式的请求会被当场拒掉——整题就停在计划上，跨平台也就没法比了。
所以这里**与 codex 版用同一套提示词模拟**（`PLAN_MODE_PREFIX`），并在「Plan来源」
列如实标注 `prompt_simulated`。这是模拟，不是真·plan 模式。

用法
----
    python runners/claude_trace_eval.py                     # 跑全部题目（默认读 testset.xlsx）
    python runners/claude_trace_eval.py --only 1,2,3        # 只跑第 1/2/3 题
    python runners/claude_trace_eval.py --preflight         # 探针题：确认取数工具真的跑通了
    python runners/claude_trace_eval.py --questions-xlsx 我的题.xlsx
    python runners/claude_trace_eval.py --approval default  # 不做定向放行（仅调试用）
    python runners/claude_trace_eval.py --approval bypass   # 全量放行（显式 opt-in）
    python runners/claude_trace_eval.py --max-followups 0   # 关闭澄清自动续答（复现原始行为）
    python runners/claude_trace_eval.py --model deepseek-v4.1-flash-huoshan  # 钉模型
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
import uuid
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
#: 计划模式提示词。Claude Code **有**真·plan 模式入口（``--permission-mode plan``），
#: 与 Codex 不同；但那份计划要靠 ``ExitPlanMode`` 的审批才能放行执行，而本脚本
#: 一律走非交互审批（默认 ``--permission-prompts none``），退出 plan 模式的请求
#: 会被当场拒掉，整题就停在计划上。为了与另两个平台**控制条件对齐**，这里仍然
#: 用提示词要求它先出计划再执行（行为上接近 plan 模式）。
#: 这是模拟，不是真·plan 模式——如实记在 trace 的 ``Plan来源`` 里（值
#: ``prompt_simulated``），报告限制章节也写明。
PLAN_MODE_PREFIX = (
    "【计划模式】请先输出一份完整的执行计划（分步骤、每步说明用什么工具取什么数），"
    "然后再按计划逐步执行并给出最终结果。计划要写全，不要省略。\n\n"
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
# claude 可执行文件定位
# ---------------------------------------------------------------------------
def resolve_claude() -> str:
    """按优先级定位 Claude Code 可执行文件。

    **原生二进制优先，`.cmd` / `.ps1` 垫片只做兜底**——Windows 下 ``subprocess``
    跑垫片会过一层 ``cmd.exe``（``claude.cmd``）或 PowerShell（``claude.ps1``），
    而 ``cmd.exe`` 把 argv 里的**换行当命令分隔符**：

        > argtest.cmd "line1\\nline2\\nline3"
        ARG=[line1]

    本项目在 codex 版上实测过这个代价：q06 的多行题面（132 字 / 6 行）只送到第一行
    「把下面这段合成财务摘要转成Markdown表格：」，模型如实回答「你的消息里也还没有
    附上财务摘要的具体内容」——这题的分是作废的，而且**看不出是采集的错**。
    Claude Code 的 npm 包同样是「`.ps1`/`.cmd` 垫片 + `bin/claude.exe` 原生二进制」
    结构，题面又走 argv，所以这里用同一套判据。DSH 不受影响：它的题面走 HTTP，
    不经 argv。
    """
    env_bin = os.environ.get("CLAUDE_BIN")
    if env_bin and os.path.exists(env_bin):
        return env_bin

    # npm 全局包里的原生二进制（optionalDependencies 里的平台包 + 自带 bin/claude.exe）。
    # 必须排在 which() 前面：which("claude.cmd") 会先命中垫片，把这个兜底变成永不执行。
    for pat in (
        os.path.expanduser(
            "~/AppData/Roaming/npm/node_modules/@anthropic-ai/claude-code/node_modules/"
            "@anthropic-ai/claude-code-*/claude.exe"
        ),
        os.path.expanduser(
            "~/AppData/Roaming/npm/node_modules/@anthropic-ai/claude-code/bin/claude.exe"
        ),
        os.path.expanduser(
            "~/.npm-global/lib/node_modules/@anthropic-ai/claude-code/bin/claude"
        ),
        os.path.expanduser("~/.claude/local/claude"),
        "/usr/local/bin/claude",
        "/opt/homebrew/bin/claude",
    ):
        hits = [h for h in glob.glob(pat, recursive=True)
                if not h.lower().endswith((".cmd", ".bat", ".ps1"))]
        if hits:
            return hits[0]

    for name in ("claude.exe", "claude"):
        p = shutil.which(name)
        if p and not p.lower().endswith((".cmd", ".bat", ".ps1")):
            return p

    p = shutil.which("claude.cmd") or shutil.which("claude.ps1") or shutil.which("claude")
    if p:
        print(f"⚠ 只找到启动垫片 {p}：它可能吃掉多行题面里的换行。"
              "请设 CLAUDE_BIN 指向原生 claude.exe 后再跑多行题面。", file=sys.stderr)
        return p

    sys.exit("找不到 claude 可执行文件，请用环境变量 CLAUDE_BIN 指定绝对路径。")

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
# ---------------------------------------------------------------------------
# 非交互模式下的「卡在确认」自救
# ---------------------------------------------------------------------------
# Claude Code 在非交互（-p）下遇到歧义会走 `AskUserQuestion` 工具（与 DSH 的
# `ask_user_question` 同源问题）：没有应答者，于是整题停在「选哪个？」，表现为
# 「任务没跑完」。这里的处理是：识别出最终输出是澄清提问（或事件流里出现过
# AskUserQuestion）后，在**同一个会话**里用
# `claude -p <回复> --resume <session_id>` 追加一轮默认答复（选推荐项），
# 让它继续把活干完。全程只有一次对话，符合「每个 query 独立对话」的约束。
CLARIFY_MARKERS = (
    "请选择", "请选一", "选一", "请确认", "请回复", "请告知", "请指示", "请问",
    "请从以下", "从以下方式中", "需要你确认", "需要你先确认", "是否允许",
    "是否需要我", "需要我继续", "你想怎么", "先确认一下", "确认执行方式",
    "请提供", "选好后", "你选一个", "回复序号", "回复对应编号", "回复编号",
    "确认后我", "你希望我", "请告知你的选择", "需要你决定",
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

#: Claude Code 的提问工具名（小写）。命中即按「停在确认」处理——即使正文里没有
#: 那几个中文提示词。实测 `AskUserQuestion` 的入参是
#: `{"questions":[{"question":…,"header":…,"options":[…],"multiSelect":…}]}`，
#: 与 DSH 的 `ask_user_question` 同构，所以沿用同一套「追加一轮默认答复」的自救。
CLARIFY_TOOLS = ("askuserquestion", "ask_user_question")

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


def asks_user_question(info: dict) -> bool:
    """事件流里是否出现过提问工具。

    与 `needs_clarification` 是**两条独立证据**：正文可能没写中文提示词（模型改用
    英文/直接列选项），这时只有工具证据能认出来；反过来正文像提问但工具没被调用，
    只靠工具证据也会漏。两者取或。
    """
    for tc in info.get("tool_calls") or []:
        if str(tc.get("name") or "").strip().lower() in CLARIFY_TOOLS:
            return True
    return False


def stuck_on_clarification(info: dict) -> bool:
    """这轮是否「停在等用户确认」——正文与工具两条证据取或。"""
    return needs_clarification(info.get("final_output") or "") or asks_user_question(info)


# ---------------------------------------------------------------------------
# 运行单题
# ---------------------------------------------------------------------------
#: 事件流「活性」的采样间隔（秒）。查一次文件大小/修改时间很便宜，2 秒足够细，
#: 又不会在四家并发跑批时把磁盘刷爆。
ACTIVITY_POLL_SECONDS = 2.0


def stream_activity(path: str) -> tuple[int, int]:
    """事件流的活性指纹 ``(字节数, 纳秒级修改时间)``；文件还不存在时返回 ``(-1, -1)``。

    为什么用「文件有没有长大」而不是「进程有没有消息」：claude 的 stdout 就是
    这个文件，脚本另开一条 IPC 去问「你还活着吗」既多余又不可靠（CLI 没有这种
    接口）。文件一动就是它在产出，停住才是我们要抓的信号。
    """
    try:
        st = os.stat(path)
    except OSError:
        return (-1, -1)
    return (st.st_size, st.st_mtime_ns)


class StreamLiveness:
    """按「事件流还有没有在动」判一次 CLI 调用是**活着**还是**挂住**。

    两道闸，量的是两件不同的事：

    * ``idle_stall``：事件流静默到这么久，且**没有**看得见的在途操作 → 判无进展。
      这一条量的是「模型该产出却没产出」。
    * ``inflight_stall``：**一轮作答还没收口**时的静默上限，改用它封顶。

    为什么必须有第二道闸：claude 的 stdout **只在「一步走完」时才落一条事件**
    （那条 ``assistant`` 消息），生成过程本身不流式。实测**成功**的 Claude 运行里
    就有长静默——在 43 份历史事件流上逐段量过（把 ``tool_progress`` /
    ``thinking_tokens`` 这类增量计为活性）：

      * 一次工具调用（``tool_use`` → ``tool_result``）最长静默 **118.4 秒**；
      * 一次会话压缩（``hook_started/hook_response SessionStart:compact`` 到摘要
        注入的那条 ``user`` 文本）最长静默 **247.6 秒**；
      * 一次纯生成（``tool_result`` → 下一条 ``assistant``）最长静默 **82.7 秒**。

    只用 60 秒一道闸会把这些**全部**当成挂起剪掉——那是拿误杀换灵敏度，比不改更糟。
    所以「一步已开始、还没收到它的事件」时改用 ``inflight_stall``（跑批侧 600 秒，
    是上面最大值的 2.4 倍），60 秒只留给「连一步都没起步」的状态（CLI 起不来、
    收口后不收工）。

    状态靠**增量解析事件流**得出，不是靠猜：assistant 消息里的 ``tool_use`` 记进来、
    对应 ``tool_result`` 回来时销掉；压缩由 ``SessionStart:compact`` 这对 hook 夹住；
    ``result`` 一到就说明这一轮收口了。解析只读上次读到的那个字节之后的部分，
    跑一小时也只有几 MB。
    """

    def __init__(self, events_path: str, idle_stall: int, inflight_stall: int):
        self.path = events_path
        self.idle_stall = max(0, int(idle_stall or 0))
        self.inflight_stall = max(0, int(inflight_stall or 0))
        self.last_sig = stream_activity(events_path)
        self.last_change = time.time()
        self.quiet = 0.0
        self.offset = 0            # 已解析到事件流的第几个字节
        self.pending: set[str] = set()   # 发出去还没回来的 tool_use id
        self.compacting = False
        self.in_turn = False       # 一轮作答已经开始、还没收到 result

    # -- 事件流增量解析 ---------------------------------------------------
    def _drain(self) -> None:
        """把事件流里**新写出来的完整行**读进来，更新「在途操作」状态。"""
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return
        if size < self.offset:
            # 文件被截断了（append=False 的新一轮）：重新从头认。
            self.offset = 0
            self.pending.clear()
            self.compacting = False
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
                continue           # 半截行/非 JSON 行都不算数
            if isinstance(ev, dict):
                self._apply(ev)

    def _apply(self, ev: dict) -> None:
        kind = ev.get("type")
        if kind in ("assistant", "user"):
            # 有 assistant/user 消息就说明这一轮在推进（``result`` 才算收口）。
            self.in_turn = True
            for block in (ev.get("message") or {}).get("content") or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use" and block.get("id"):
                    self.pending.add(str(block["id"]))
                elif block.get("type") == "tool_result":
                    self.pending.discard(str(block.get("tool_use_id") or ""))
        elif kind == "system" and ev.get("hook_name") == "SessionStart:compact":
            # 压缩要先把整段会话交给模型摘要，这一段本来就**不会有**任何事件。
            self.compacting = ev.get("subtype") == "hook_started"
        elif kind == "result":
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
        """有没有「已经起步、还没走完」的一步——有的话静默是预期行为，不按 60 秒切。"""
        return self.in_turn or bool(self.pending) or self.compacting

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
            what.append(f"在途工具 {len(self.pending)} 个")
        if self.compacting:
            what.append("会话压缩中")
        if self.in_turn:
            what.append("一轮作答未收口")
        state = ("、".join(what)) if what else "无在途操作"
        return f"事件流静默 {self.quiet:.0f}s（{state}）"


def _wait_for_cli(proc, events_path: str, timeout: int,
                  idle_stall: int = 0, inflight_stall: int = 0) -> dict:
    """等 CLI 退出；``timeout`` / ``idle_stall`` 两道闸各自可关。

    * ``timeout``（秒，0 = 不限）是**固定作答窗口**，2026-10-27 起默认关掉：
      它既会剪掉"慢但还活着"的格子，又拦不住"一直没动静"的格子。
    * ``idle_stall``（秒，0 = 关闭）是**活性**判据：事件流静默够久且没有在途操作
      就按无进展切停。有在途操作时由 ``inflight_stall`` 封顶。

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


def _exec_claude(cmd: list, workdir: str, env: dict, timeout: int,
                 events_path: str, stderr_path: str, append: bool,
                 idle_stall: int = 0, inflight_stall: int = 0) -> dict:
    """执行一次 claude 进程；事件流写到 events_path（append=True 时追加）。"""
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


# ---------------------------------------------------------------------------
# 审批 / 模型 / 目录 参数拼装
# ---------------------------------------------------------------------------
#: 本脚本支持的审批策略。默认 mcp-auto：只把指定 MCP server 的工具列进允许清单，
#: 其余审批策略一律不动，也不碰 --dangerously-skip-permissions。
#:
#:   mcp-auto  --permission-mode auto + --allowedTools mcp__<server>（默认）
#:   default   什么都不放行，只声明「没人应答」（仅调试用）
#:   dont-ask  --permission-mode dontAsk + 允许清单（需要提问的一律拒，不问）
#:   bypass    --permission-mode bypassPermissions + --dangerously-skip-permissions
#:             （显式 opt-in；脚本默认不用，报告里要如实登记）
APPROVAL_CHOICES = ("mcp-auto", "default", "dont-ask", "bypass")

#: 跑批命令的核心参数。Claude Code 升级删改参数时，在开跑前直接失败，
#: 比让每一题各报一次 "unknown option" 更容易定位。
REQUIRED_CLI_FLAGS = (
    "output-format", "verbose", "forward-subagent-text", "permission-mode",
    "permission-prompts", "session-id", "resume",
)

#: 只在用户显式启用时才拼的参数；缺了只告警，不影响默认跑法。
OPTIONAL_CLI_FLAGS = ("allowedTools", "allowed-tools", "model", "effort", "add-dir")


def missing_cli_flags(claude_bin: str, flags) -> list[str]:
    """检查 ``claude --help`` 里是否还有这些长参数；拿不到 help 时返回空。"""
    try:
        out = subprocess.run([claude_bin, "--help"], capture_output=True, timeout=60)
    except Exception:
        return []
    text = ((out.stdout or b"") + (out.stderr or b"")).decode("utf-8", "replace")
    return [f"--{flag}" for flag in flags if f"--{flag}" not in text]

#: 非交互下必须声明「谁来回答权限询问」为 none。
#:
#: 默认值是 ``host``（SDK host / --permission-prompt-tool）。本脚本是 `-p` 裸调用，
#: 没有 host，实测结果就是「需要询问的调用当场被拒」，报文
#: ``Claude requested permissions to use <tool>, but you haven't granted it yet.``。
#: 显式给 ``none`` 只是把这件事说清楚，行为一致；不给的话同样是拒，但会在事件流里
#: 留下一条 ``system`` 级的等待痕迹，且不同版本口径可能变。DSH 那边实测「没人应答
#: 时审批会一直排队挂到看门狗」，所以这里宁可显式关掉。
PERMISSION_PROMPTS = "none"


def approval_flags(approval: str, mcp_server: str) -> list[str]:
    """审批策略 → claude 参数。"""
    flags = ["--permission-prompts", PERMISSION_PROMPTS]
    if approval == "mcp-auto":
        # 定向放行：只允许指定 MCP server 的工具自动执行。
        return ["--permission-mode", "auto",
                "--allowedTools", f"mcp__{mcp_server}"] + flags
    if approval == "dont-ask":
        return ["--permission-mode", "dontAsk",
                "--allowedTools", f"mcp__{mcp_server}"] + flags
    if approval == "bypass":
        return ["--permission-mode", "bypassPermissions",
                "--dangerously-skip-permissions"] + flags
    return ["--permission-mode", "auto"] + flags


def model_flags(model: str) -> list[str]:
    """模型钉子。空串 = 不传，让 Claude Code 用它自己的默认（settings.json 里的）。"""
    return ["--model", model] if model else []


def add_dir_flags(dirs) -> list[str]:
    flags: list[str] = []
    for d in dirs or ():
        flags += ["--add-dir", d]
    return flags


def claude_projects_dir() -> str:
    """Claude Code 自己的会话库根目录。

    转义规则（cwd → 目录名）是 Claude Code 的内部细节：实测
    ``E:\\work\\project`` → ``e--work-project``（``E:`` 两个字符各变一个 ``-``，
    ``_`` 也变 ``-``）。脚本**不实现这个转义**，只用 ``**`` 递归找带本题 session id
    的那份文件——猜错转义会静默去找一个空目录，那种错最难查。
    """
    return os.path.join(os.path.expanduser("~"), ".claude", "projects")


def find_session_transcript(session_id: str) -> str | None:
    """按 session id 找 Claude Code 自己写的会话 transcript（找不到返回 None）。

    只用于「诊断」表和实跑模型的兜底取证；主链路一律读我们自己落的
    ``qNN.jsonl``（stdout 的 stream-json），不依赖这个文件的存在。
    """
    if not session_id:
        return None
    pat = os.path.join(claude_projects_dir(), "**", f"{session_id}.jsonl")
    hits = glob.glob(pat, recursive=True)
    return hits[0] if hits else None


def run_query(
    claude_bin: str,
    idx: int,
    question: str,
    *,
    approval: str = "mcp-auto",
    mcp_server: str = "gildata",
    timeout: int,
    run_dir: str,
    base_env: dict,
    model: str = "",
    max_followups: int = 2,
    reply: str = None,
    plan_mode: bool = False,
    add_dirs=(),
    idle_stall: int = 0,
    inflight_stall: int = 0,
) -> dict:
    """跑一道题，返回原始记录（含时间、退出码、事件文件路径）。

    首轮 `claude -p <题面> --session-id <uuid4>` 起新对话；若最终输出停在
    「等你确认」上（正文提示词或 AskUserQuestion 工具任一命中），则用
    `claude -p <答复> --resume <session_id>` 在**同一对话**内追加答复，最多
    max_followups 轮。

    会话 id 由脚本自己生成并传给 `--session-id`，而不是事后从事件流里解析：
    ① 避免「解析失败就没法续答」；② 让「Thread ID」这一列在首轮跑之前就已确定，
    超时被杀的那次也留得下 id（事件流只写了 system/init 也够）。

    ``plan_mode`` 为真时给首轮题面加 ``PLAN_MODE_PREFIX``——只对 Dynamic 题开，
    理由与实现见该常量的注释（Claude Code 有真 plan 模式入口，但非交互审批下
    出不来，所以与 codex 版共用提示词模拟）。

    ``timeout`` 为 0 表示**不限墙钟**；这一格的死活由 ``idle_stall`` 与
    ``inflight_stall`` 两道活性闸判（见 :class:`StreamLiveness`）。
    """
    qid = f"q{idx:02d}"
    workdir = os.path.join(run_dir, qid)
    os.makedirs(workdir, exist_ok=True)

    events_path = os.path.join(run_dir, f"{qid}.jsonl")
    stderr_path = os.path.join(run_dir, f"{qid}.stderr.txt")
    prompt = (PLAN_MODE_PREFIX + question) if plan_mode else question
    session_id = str(uuid.uuid4())

    perm = approval_flags(approval, mcp_server)
    mdl = model_flags(model)
    dirs = add_dir_flags(add_dirs)
    #: 两个轮次共用的骨架。`--forward-subagent-text` 必须显式打开：子 Agent 的
    #: 文本/思考/工具调用只有它才会带 `parent_tool_use_id` 转发出来，否则
    #: 「子Agent*」四张表只能拿到 AgentOutput 里的汇总数字，逐次 I/O 全丢。
    #: `--verbose` 是 stream-json 的前置条件（`-p --output-format stream-json` 缺它
    #: 直接报错退出）。stream-json 默认不含 `stream_event` 增量块（那要
    #: `--include-partial-messages`），事件量可控。
    common = (["--output-format", "stream-json", "--verbose",
               "--forward-subagent-text"] + perm + mdl + dirs)

    print(f"\n{'=' * 78}\n[{qid}] {question.splitlines()[0][:60]}...")
    print(f"[{qid}] workdir={workdir}  approval={approval}  session={session_id}")
    if plan_mode:
        print(f"[{qid}] 计划模式（提示词模拟）")

    started = datetime.now().astimezone()
    t0 = time.time()
    returncode = None
    timed_out = False
    #: 事件流静默到阈值、没有在途操作（见 ``StreamLiveness``）→ 判无进展收工。
    #: 与 ``timed_out`` 分开记账：前者是「没动静」，后者是「用满了钟表窗口」。
    stalled = False
    stall_why = ""
    spawn_error = None
    thread_id = None
    rounds = 0
    #: 一次「单题」总共只有 ``timeout`` 秒，**续答轮共用它**，不各发一份。
    #: 2026-10-18 改：原来每一轮都把完整的 ``timeout`` 递给 ``_exec_claude``，于是
    #: 「停在澄清提问 → 自动续答」这条路径会给这一格发**两到三倍**的作答窗口。
    #: 同批 Claude q07 因此跑到 2114.9 秒（首轮停在澄清、续答轮又拿满一整份），
    #: 而其余几家最多只有一份——同步批「同组同一条墙钟线收口」的保证
    #: 就被这一家悄悄绕过了。q08 的 1310.3 秒也是同一个形状。
    #: ``timeout`` 为 0 时不设截止（deadline=0），续答轮由活性闸而不是钟表收口。
    deadline = (t0 + max(1, int(timeout))) if timeout else 0.0

    for k in range(max_followups + 1):
        if k == 0:
            # `--session-id` 只在首轮给：续答轮用 `--resume`，两个一起给会报错。
            cmd = ([claude_bin, "-p", prompt, "--session-id", session_id] + common)
        else:
            if not thread_id:
                break
            remain = (deadline - time.time()) if deadline else 0.0
            if deadline and remain < MIN_FOLLOWUP_SECONDS:
                # 首轮把窗口用完了。再起一轮只会立刻被砍，白花一次 CLI 启动，
                # 而且会把「超时」的现场覆盖成一轮新的空跑。
                print(f"[{qid}] 首轮已用掉 {time.time() - t0:.0f}s，"
                      f"剩余不足 {MIN_FOLLOWUP_SECONDS:.0f}s → 不再自动续答")
                break
            print(f"[{qid}] 检测到停在澄清提问 → 同一会话内自动续答（第 {k} 轮"
                  + (f"，剩余 {remain:.0f}s）" if deadline else "）"))
            cmd = ([claude_bin, "-p", (reply or DEFAULT_REPLY),
                    "--resume", thread_id] + common)

        # 每一轮只拿「距统一截止还剩多久」，续答轮因此不会额外延长这一格的窗口。
        round_budget = (max(MIN_FOLLOWUP_SECONDS, int(deadline - time.time()))
                        if deadline else 0)
        r = _exec_claude(cmd, workdir, base_env, round_budget, events_path,
                         stderr_path, append=(k > 0),
                         idle_stall=idle_stall, inflight_stall=inflight_stall)
        rounds += 1
        returncode = r["returncode"]
        timed_out, stalled = r["timed_out"], r["stalled"]
        spawn_error = r["spawn_error"]
        if stalled:
            print(f"[{qid}] ⏱ {r['stall_why']} → 判无进展，按现状收工")

        events, _ = read_jsonl(events_path)
        info = classify_items(events)
        thread_id = info["session_id"] or thread_id or session_id

        if timed_out or stalled or spawn_error or returncode != 0:
            break
        if k >= max_followups:
            break
        if not stuck_on_clarification(info):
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
        #: 会话 id（列名仍是「Thread ID」，与另两个平台对齐）。首轮 `--session-id`
        #: 钉住的 id，续答轮的 `--resume` 用的也是它。
        "thread_id": thread_id,
        "session_id": thread_id,
        "rounds": rounds,
        # 本题是否用了「计划模式」提示词注入（非真·plan 模式，见 PLAN_MODE_PREFIX）。
        "plan_mode": plan_mode,
        #: 请求时用的模型（**配置声明值**，仅供「诊断」表对账；「模型」列一律用
        #: `observed_model()` 的服务端回报值）。
        "model_requested": model,
    }

# ---------------------------------------------------------------------------
# 瞬时故障重试
# ---------------------------------------------------------------------------
#: 单题最大尝试次数：1 次原始 + 2 次重试。
MAX_ATTEMPTS = 3

#: 判定「实质回答」的字符下限。低于此值视为没有作答。
MIN_SUBSTANTIVE_CHARS = 200

#: 一轮 CLI 至少要剩这么多秒才值得起（见 ``run_query`` 的统一截止）。
#: 低于它就不要再起续答轮：那只会立刻被砍，白花一次 CLI 启动。
MIN_FOLLOWUP_SECONDS = 60.0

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
    # Claude Code / Anthropic 兼容网关（2026-10-16 实测补入）。本机网关会回
    # `system/api_retry` 事件并指数退避；退避用尽时进程以非 0 退出、stderr 里是
    # 连接层原话。以下都是**同一类瞬时基础设施故障**：同一请求重发会成功。
    # 与上面的通用条目同理，各脚本按「同一份名单」维护，故 claude 专属条目也写全。
    "overloaded", "server_error", "internal server error", "529",
    "rate_limit", "fetch failed", "econnreset", "enotfound",
    "connection error", "stream disconnected", "timed out",
)


#: 网关**拒收请求体**（配置/协议不兼容）类特征。与 TRANSIENT_MARKERS 的区别：
#: 这类错误发生在请求层面，轮次根本没跑起来，跟"这题答成什么样"无关，所以
#: 即使事件流里已经有过渡性文本（如 plan 模式的计划正文）也算没跑完，重试安全。
#: 2026-10-14 实测：`400 [invalid_params] json: unknown field "summary"`，题题逐字相同。
#: 另两个脚本分别由 `gateway_compat_flags()` / 派发 preset 从源头规避，这里是兜底——
#: 若网关再改协议，至少会重试并最终**显形**，而不是静默一次都不重试。
#: 2026-10-16 补充（Claude Code）：本机实测 `claude -p` 会对网关不认的模型名反复
#: 重试（`system/api_retry` 连发 10 次、`retry_delay_ms` 指数退避），同时在 stderr
#: 打 `[claude-code:unrecognized_model] {"model":…,"query_source":"sdk"}`。它同样是
#: **请求层面的配置/协议不兼容**（换模型名就能跑），不是 harness 答错了，所以并进
#: 这一类：轮次没跑起来，重试安全，而且重试后仍失败会**显形**。
CONFIG_REJECT_MARKERS = (
    "unknown field", "invalid_params", "unexpected argument", "unrecognized_model",
    # 2026-10-27 实测补入：网关拒收**含工具结果**的 /messages 请求体，
    # 回 `400 messages: Unexpected role "tool". Allowed roles are "user",
    # "assistant" or "system"`。Claude Code 把 tool_result 发过去就整轮死掉。
    #
    # 为什么算「重试安全」而不是「重发也救不回来」：**同一个请求体两次调用结果不同**
    # （实测：一次 400、一次 200 带正常回复），说明网关后面是一池后端、只有一部分
    # 认 tool 消息。Claude Code 自己在**同一 session** 内也重试了 4 次（错误串里
    # 连排 4 个 request id）却全灭——粘在后端上的会话换后端要**换 session** 才行，
    # 而 runner 级重试正是新建 session（`MAX_ATTEMPTS` 次全新进程 + 全新 session）。
    # 代价可控（每次都受 --idle-stall 约束），收益是把「抽到坏后端」从整格报废
    # 变成再抽一次：20261027-010104 那批 34 格里 22 格死在这条上，只有 7 格跑通。
    # 放在 CONFIG_REJECT_MARKERS 而非 TRANSIENT_MARKERS，是因为这一支在
    # `answer_chars` 判据**之前**返回——死在半路的会话往往已经吐了几千字正文，
    # 走 TRANSIENT 分支会被那道理据挡下、一次都不重试。
    "messages: unexpected role",
)


#: 网关「不认这个模型名」的形态。**这不是作答失败**：请求压根没被受理，
#: 整格几秒就错误终止（本机实测 5.0s）。20261027-130211 实测：跑批侧给 Claude
#: 钉了 ``claude-haiku-5-5``，网关目录里没有这个模型，于是那一格判成失败 →
#: 同题另外三家跟着重发一遍（723 秒）→ 动态 Gold 也取不到（整批准入 BLOCKED）。
#: 钉模型本身应该由 ``harness_config.toml`` 的 ``[models.gold].pin`` 决定，留空
#: 就用 Claude Code 自己的配置；这条判据只负责**别把它记成平台答不出来**。
#: 只认这些**模型不可用**的专用措辞，**刻意不认裸的 ``unrecognized_model``**：
#: 那条 stderr 告警在**成功**的运行里也会打（2026-10-27 本机实测：不传 ``--model``、
#: 用 settings.json 的 ``deepseek-v4.1-flash-huoshan``，result 是 success，
#: stderr 里照样有 ``[claude-code:unrecognized_model]``）。拿它当判据的话，
#: 任何一次真失败只要伴随这条常驻告警就会被读成「配置问题」，于是既不记失败、
#: 又把补跑缩成按格补——错得比原来还隐蔽。
MODEL_CONFIG_MARKERS = (
    "there's an issue with the selected model",
    "may not exist or you may not have access",
    "run --model to pick a different model",
)


def model_config_fault(rec: dict) -> bool:
    """这一格是不是「钉的模型网关不认」这类**跑批配置问题**（不是作答失败）。

    真正的失败形态是 result 的 error 文本里写着 "There's an issue with the selected
    model (X). It may not exist or you may not have access to it."（见 20261027-130211
    的 Claude.q01.log）。这里同时扫事件流错误项与 stderr，但只匹配上面那几句专用措辞。
    """
    info = _rec_info(rec)
    parts = [str(m) for m in (info.get("errors") or [])]
    parts.append(_stderr_text(rec))
    blob = " | ".join(parts).lower()
    return any(m in blob for m in MODEL_CONFIG_MARKERS)


def _rec_info(rec: dict) -> dict:
    """重读事件流并结构化——重试判定与 build_row 各自解析一次，互不干扰。"""
    events, _ = read_jsonl(rec["events_path"])
    return classify_items(events)


#: **良性告警**项。它们出现在事件流/告警里，但每一轮都会发、与本题跑成什么样无关，
#: 退出码也是 0：
#:   - Model metadata for `X` not found. Defaulting to fallback metadata...
#:     （Codex 的网关模型不在自带 catalog 里，回退默认元数据）
#:   - Skill descriptions were shortened to fit the skills context budget...
#:     （Codex 的 skill 描述超预算被截断）
#:   - Claude Code 的 hook 失败，如 `hook_response.outcome == "error"` 配
#:     `Failed to run: EPERM: operation not permitted, mkdir '~/.claude/session-env/…'`
#:     （会话级 hook 在受限沙箱里建不了目录；实测会话照常跑完，只是少了个 hook）
#:   - `[claude-code:unrecognized_model]` 单条 stderr 告警（真正的**致命**形态是
#:     它伴随 api_retry 用尽一起出现，那种由 CONFIG_REJECT_MARKERS 认，不靠这条）
#: 它们仍然要进「错误/告警」列（那是如实披露），只是不参与"是否错误终止"的判定。
BENIGN_ITEM_ERRORS = (
    "model metadata for",
    "skill descriptions were shortened",
    "hook_response",
    "session-env",
    "unrecognized_model",
)


def _is_benign_error(msg: str) -> bool:
    low = msg.lower()
    return any(m in low for m in BENIGN_ITEM_ERRORS)


def _stderr_text(rec: dict, *, drop_benign: bool = False) -> str:
    """本次运行的 stderr 尾巴。

    ``drop_benign=True`` 时剔掉 ``BENIGN_ITEM_ERRORS`` 那些**每一轮都打**的告警
    行。它们不携带失败信息，却会污染「按文本判故障类型」的取词——见
    :func:`transient_failure` 里那一段为什么必须这么写。
    """
    path = str(rec.get("stderr_path") or "")
    if not path or not os.path.exists(path):
        return ""
    try:
        with open(path, "rb") as handle:
            text = handle.read()[-4000:].decode("utf-8", errors="replace")
    except OSError:
        return ""
    if not drop_benign:
        return text.strip()
    return "\n".join(line for line in text.splitlines()
                     if line.strip() and not _is_benign_error(line))


def _structured_errors(rec: dict) -> list[str]:
    """事件流里的顶层错误项，去掉 ``BENIGN_ITEM_ERRORS`` 那几条良性告警。"""
    return [str(m) for m in _rec_info(rec).get("errors") or []
            if m and not _is_benign_error(str(m))]


def terminal_error(rec: dict) -> str | None:
    """一次运行是否以**错误态**终止；是则返回错误文本（可能为空串），否则 None。

    三类都算：①启动失败（`spawn_error`，如 claude 二进制找不到）；
    ②stdout 流里的顶层 `error` 项（`BENIGN_ITEM_ERRORS` 那几条良性告警除外——
    它们每轮都发、退出码仍是 0，算"有告警"不算"错误终止"）；③退出码非 0。
    取数工具报错是 harness 的真实行为，不算故障。

    返回值是**给人看的**：它含 stderr 原文。判「要不要重试」时不能直接扫它，
    见 :func:`transient_failure`。
    """
    if rec.get("spawn_error"):
        return str(rec["spawn_error"])
    parts: list[str] = _structured_errors(rec)
    if rec.get("returncode") not in (0, None):
        parts.append(_stderr_text(rec) or f"退出码 {rec['returncode']}")
    if not parts:
        return None
    return " | ".join(parts)


def answer_chars(rec: dict) -> int:
    """本次运行最终回答的字符数。"""
    return len(_rec_info(rec).get("final_output") or "")


def _dead_session(rec: dict) -> bool:
    """整轮一次工具调用、一段正文、一个 result 都没有：会话压根没起来。

    「静默」有两种：模型在想（事件流本来就不流式，实测压缩静默 247.6s）和会话
    压根没起来（只剩 ``system/init`` 与 hook 两条）。前者重跑只是把成本翻倍；
    后者重跑是**换一次抽签**——20261027 实测网关对含工具结果的 ``/messages``
    请求约一半回 400、还会偶发整轮不响应，同一个 session 已经废了，而 runner
    级重试建的正是新 session。判据卡「有没有产出」，不卡「静默了多久」。
    """
    info = _rec_info(rec)
    return (not info.get("tool_calls") and not info.get("final_output")
            and not info.get("results"))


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

    第 4 条里两类特征串的**取词范围不一样**，这一点必须分开写：

    * ``CONFIG_REJECT_MARKERS`` 只在**真错误文本**里认——结构化错误项，加上剔掉
      良性行之后的 stderr。不能扫 ``terminal_error()`` 那一整串，因为它含 stderr
      原文：Claude Code **每一轮**都会在 stderr 打一行
      ``[claude-code:unrecognized_model] {"model":…}``（网关的模型目录里没有这个钉住
      的模型名，请求照常成功），而它**既**在 ``BENIGN_ITEM_ERRORS`` 里、
      **又**是 ``CONFIG_REJECT_MARKERS`` 之一。两条一叠加，「退出码非 0」就等价于
      「网关拒收请求体」，于是**任何**失败都会被整格重发到 ``MAX_ATTEMPTS`` 次。
      20261027-010104 实测 q03（首次打到 ``blocking_limit``、留下 136 行事件流
      与 24 万 token）、q05、q07 三格就是这样白烧了一整次尝试，
      而它们真正的死因是 ``Prompt is too long · automatic compaction
      failed`` / ``400 messages: Unexpected role "tool"`` 这类**重发也救不回来**的错。
    * ``TRANSIENT_MARKERS`` 仍按 ``terminal_error()`` 的整串扫。它的特征串（连接层、
      5xx、429…）不会出现在良性告警里，扫全串不会误伤，而多一份
      stderr 原文只会多一点命中机会。
    """
    if rec.get("timed_out") or rec.get("stalled"):
        # 死会话例外：整轮零产出就被活性闸切停的，不是「慢」而是「没起来」——
        # 新建 session 就是换一次后端抽签，代价只有一个静默窗口。见 _dead_session。
        return ("会话未起来（整轮零产出就被活性闸切停）"
                if _dead_session(rec) else None)
    err = terminal_error(rec)
    if err is None:
        return None
    low_cfg = "\n".join([*_structured_errors(rec),
                         _stderr_text(rec, drop_benign=True)]).lower()
    if any(m.lower() in low_cfg for m in CONFIG_REJECT_MARKERS):
        return err
    if answer_chars(rec) >= MIN_SUBSTANTIVE_CHARS:
        return None
    if not err:
        return "网关返回 error 但未附详情"
    low = err.lower()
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


# Claude Code 的 stream-json 事件里，工具调用一律长成 assistant 消息里的
# ``content[].type == "tool_use"`` 块（MCP 工具的名字已是 ``mcp__<server>__<tool>``
# 这种规范形态，直接用）。这里只列「非工具」的块类型与需要单独归类的工具名。
NON_TOOL_BLOCKS = {"text", "thinking", "redacted_thinking"}

#: 真正会拉起子 Agent 的工具名（**精确匹配**，不做正则宽匹配）。
#: 实测 Claude Code 的子 Agent 工具就叫 ``Task``（入参 schema 是 sdk-tools.d.ts 的
#: ``AgentInput``、回包是 ``AgentOutput``），另有 ``Agent`` 这一写法。
#: 这里刻意不用 codex 版那种 ``(spawn|delegate|subagent|…)`` 模糊正则：
#: 模糊匹配会把 ``SendMessage``/``ListAgents`` 之类的正常工具算进来。
SUBAGENT_TOOL_NAMES = {"task", "agent"}

#: Skill 工具名（小写精确匹配）。Claude Code 的 skill 是靠 ``Skill`` 工具加载的，
#: 入参里有 skill 名（``{"skill": "stock-analysis"}`` 形态）。
SKILL_TOOL_NAMES = {"skill"}

# ① 从工具参数里的路径反推 skill：…/skills/<name>/… 或 <name>/SKILL.md
SKILL_PATH_RE = re.compile(r"[\\/]skills[\\/]([^\\/\s\"'<>|]+)")
SKILL_FILE_RE = re.compile(r"([A-Za-z0-9][\w.\-]*)[\\/]SKILL\.md", re.I)
# ② 从 agent 文本里扫 skill 名（kebab-case slug，如 stock-analysis），用于「提及但未加载」的情况
SKILL_NAME_RE = re.compile(r"(?<![A-Za-z0-9])([a-z][a-z0-9]*(?:-[a-z0-9]+){1,60})(?![A-Za-z0-9])")
#: Skill 工具入参里可能放 skill 名的键（不同版本/不同插件写法不一）。
SKILL_ARG_KEYS = ("skill", "skill_name", "skillName", "name", "command", "skill_id")

#: 会「拉起子 Agent」的**宽**正则，只用于**告警**（「派生了但没确证」），
#: 不用于创建子 Agent 记录——那必须靠 SUBAGENT_TOOL_NAMES 精确命中 +
#: 拿到 agentId，否则会把普通工具误算成子会话（codex 版踩过这个坑）。
AGENT_TOOL_RE = re.compile(
    r"(spawn_agent|create_agent|delegate|dispatch_agent|subagent|sub_agent"
    r"|task_agent|run_agent|agent_task|new_agent|^agent$|^task$)", re.I)

#: Claude Code stream-json 的顶层事件类型；出现集合之外的类型时进「诊断」表的
#: 直方图，便于发现新版本新增的事件（如 task_started / subagent_stats）。
KNOWN_EVENT_TYPES = {
    "system", "assistant", "user", "result", "stream_event", "attachment",
    "compact_boundary", "tool_progress", "tool_use_summary", "prompt_suggestion",
}
#: 已知的 system 子类型。
KNOWN_SYSTEM_SUBTYPES = {
    "init", "api_retry", "hook_started", "hook_response", "compact_boundary",
    "status", "files_persisted", "task_started", "task_updated", "memory_saved",
    # 实测 2.1.260 每轮思考会刷一串 ``system/thinking_tokens``（单条带
    # ``estimated_tokens`` / ``estimated_tokens_delta`` 的增量估算）。它只是流式
    # 估算、不是服务端 usage（同一批实测 delta 之和 146，而思考正文 444 字），
    # 所以只当**已知类型**记账，不进「推理Token」列，也不报「未知事件类型」。
    "thinking_tokens",
    # 2.1.318 起多了一条纯提示（如 auto mode 计费说明）。它不影响作答，
    # 但会以 ``system/informational`` 出现在流里；不登记会被误报成未知事件。
    "informational",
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


def _text_of_content(content) -> str:
    """把 tool_result 的 ``content`` 归一化成字符串。

    Claude Code 的 tool_result ``content`` 可能是字符串、也可能是
    ``[{"type":"text","text":…}]`` 这类块数组（MCP 工具与部分内置工具就走后者）。
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, dict):
                t = c.get("text")
                if t is None:
                    t = _jsonify(c)
                parts.append(str(t))
            else:
                parts.append(str(c))
        return "\n".join(parts)
    return _jsonify(content)


def _tool_error_text(block: dict) -> str:
    """tool_result 块的错误文本。``is_error`` 为真时才有。"""
    if not block.get("is_error"):
        return ""
    return _text_of_content(block.get("content")) or "工具返回错误"


def _blank_usage() -> dict:
    return {
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "cache_write_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_output_tokens": 0,
    }


def _add_usage(acc: dict, u: dict) -> None:
    """把 Claude 的 ``usage`` 累加进统一口径。

    口径映射（与 COLUMNS 的注释一致）：

    ============================  ========================================
    Claude Code                   trace 列
    ============================  ========================================
    ``input_tokens``              输入Token（**net**：不含缓存命中/写入）
    ``cache_read_input_tokens``   缓存Token(读)
    ``cache_creation_input_tokens``  缓存Token(写)
    ``output_tokens``             输出Token
    ``output_tokens_details.thinking_tokens`` / ``thinkingTokens``  推理Token
    ============================  ========================================

    累加的是**每一次 API 调用**的用量（每个 assistant 消息一次），所以得到的是
    整次会话真正计费的总量，与 codex 版逐 turn 累加同一口径。
    """
    if not isinstance(u, dict):
        return
    def num(*keys):
        for k in keys:
            v = u.get(k)
            if isinstance(v, (int, float)):
                return int(v)
        return 0
    acc["input_tokens"] += num("input_tokens", "inputTokens")
    acc["cached_input_tokens"] += num("cache_read_input_tokens", "cacheReadInputTokens")
    acc["cache_write_input_tokens"] += num("cache_creation_input_tokens",
                                           "cacheCreationInputTokens")
    acc["output_tokens"] += num("output_tokens", "outputTokens")
    acc["reasoning_output_tokens"] += num("thinking_tokens", "thinkingTokens")
    details = u.get("output_tokens_details")
    if isinstance(details, dict):
        acc["reasoning_output_tokens"] += int(details.get("thinking_tokens") or 0)


def _finalize_usage(acc: dict) -> dict:
    acc = dict(acc)
    # 总Token = 全部计费 token。Claude 是 net 口径，所以缓存命中也要加进来，
    # 才能与 codex 的 ``input + cache_write + output``（那边 input 已含命中）
    # 语义一致：两边都是「本次会话计费的全部 token」。
    acc["total_tokens"] = (acc["input_tokens"] + acc["cached_input_tokens"]
                           + acc["cache_write_input_tokens"] + acc["output_tokens"])
    return acc


def _subtract_usage(total: dict, part: dict) -> dict:
    """从 result 的全会话用量里扣掉子 Agent，得到父会话用量。

    2.1.318 起 ``result.usage`` 是权威总量，但它**含子 Agent 的 API 调用**；
    报告里父/子必须分开（``billable_tokens`` 已经是父 + 子，不能再重复）。逐项
    相减并夹到 0，避免个别字段口径不一致时出现负数。
    """
    out = dict(total)
    for key in ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
                "output_tokens", "reasoning_output_tokens"):
        out[key] = max(0, int(total.get(key) or 0) - int(part.get(key) or 0))
    out["total_tokens"] = (out["input_tokens"] + out["cached_input_tokens"]
                           + out["cache_write_input_tokens"] + out["output_tokens"])
    return out


def _todos_of(todos) -> list[dict]:
    """TodoWrite 的一次快照 → 归一化的计划项（content / status）。

    Claude Code 的 TodoWrite 入参是 ``{"todos":[{"content","status","activeForm"}]}``，
    status ∈ pending / in_progress / completed。字段名与 codex 的 ``todo_list``
    同构，所以下游 ``extract_plan`` / ``plan_summary`` 可以完全复用。
    """
    out: list[dict] = []
    for ti in todos or []:
        if isinstance(ti, dict):
            out.append({
                "content": str(ti.get("content") or ti.get("text") or ""),
                "status": str(ti.get("status") or ""),
            })
        else:
            out.append({"content": str(ti), "status": ""})
    return out


def classify_items(events: list[dict]) -> dict:
    """把 ``--output-format stream-json`` 事件流拆成结构化 trace。

    事件骨架（实测 2.1.318）：

        {"type":"system","subtype":"init","session_id":…,"model":…,"tools":[…],
         "mcp_servers":[…],"permissionMode":…,"slash_commands":[…],"plugins":[…]}
        {"type":"system","subtype":"api_retry","attempt":…,"error":…}
        {"type":"assistant","message":{…anthropic message,含 content[] 与 usage…},
         "parent_tool_use_id":null|"<父工具调用 id>","session_id":…}
        {"type":"user","message":{"content":[{"type":"tool_result",…}]},…}
        {"type":"result","subtype":"success"|"error_*","is_error":…,"result":…,
         "duration_ms":…,"duration_api_ms":…,"num_turns":…,"usage":{…},
         "modelUsage":{…},"permission_denials":[…],"total_cost_usd":…}

    三种消息的归属靠 ``parent_tool_use_id`` 区分：为空是主 Agent，非空是某个子
    Agent 的旁支（``--forward-subagent-text`` 才会转发）。主/子分开记账，子会话的
    用量才能单列进「子AgentToken」而不与父会话重复计数。
    """
    session_id = ""
    init: dict = {}
    main_usage = _blank_usage()
    seen_usage_keys: set[tuple[str, str]] = set()
    side_usage: dict[str, dict] = {}
    result_usages: list[dict] = []
    results: list[dict] = []
    items: dict[str, dict] = {}
    main_texts: list[str] = []
    main_thinking: list[str] = []
    side_texts: dict[str, list[str]] = {}
    side_thinking: dict[str, list[str]] = {}
    todo_snapshots: list[list[dict]] = []
    errors: list[str] = []
    retries: list[dict] = []
    hook_errors: list[str] = []
    message_models: list[str] = []
    model_usage_keys: list[str] = []
    histogram: dict[str, int] = {}
    unknown: list[str] = []

    for ev in events:
        if not isinstance(ev, dict):
            continue
        etype = str(ev.get("type") or "?")
        histogram[etype] = histogram.get(etype, 0) + 1
        if etype not in KNOWN_EVENT_TYPES:
            unknown.append(etype)

        # ---------------- system ----------------
        if etype == "system":
            sub = str(ev.get("subtype") or "")
            if sub not in KNOWN_SYSTEM_SUBTYPES:
                unknown.append(f"system/{sub}")
            if sub == "init":
                session_id = str(ev.get("session_id") or session_id)
                if not init:      # 续答轮会再来一次 init，只留首轮
                    init = {
                        "model": str(ev.get("model") or ""),
                        "permissionMode": str(ev.get("permissionMode") or ""),
                        "cwd": str(ev.get("cwd") or ""),
                        "tools": list(ev.get("tools") or []),
                        "mcp_servers": list(ev.get("mcp_servers") or []),
                        "plugins": [
                            str((p or {}).get("name") or "")
                            for p in (ev.get("plugins") or [])
                            if isinstance(p, dict)
                        ],
                    }
            elif sub == "api_retry":
                retries.append({
                    "attempt": ev.get("attempt"),
                    "max": ev.get("max_retries"),
                    "status": ev.get("error_status"),
                    "error": str(ev.get("error") or ""),
                    "delay_ms": ev.get("retry_delay_ms"),
                })
            elif sub == "hook_response":
                if str(ev.get("outcome") or "").lower() == "error":
                    hook_errors.append(
                        "hook 失败 %s: %s" % (ev.get("hook_name") or "?",
                                             str(ev.get("output") or "").strip()[:300])
                    )
            continue

        # ---------------- assistant ----------------
        if etype == "assistant":
            msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
            parent = str(ev.get("parent_tool_use_id") or "")
            if not parent and msg.get("model"):
                mname = str(msg["model"]).strip()
                # ``<synthetic>`` 是 CLI 在 API 失败/重试未成时自己造的占位模型名
                # （实测网关连不上时出现过），不是服务端回报。收进来会让失败批次的
                # 「模型」列变成假值，所以按「拿不到观测值就留空」的原则剔掉。
                if mname and not mname.startswith("<"):
                    message_models.append(mname)
            # 2.1.318 把同一条 assistant message 拆成 thinking / text 两条事件，
            # 两条都带同一份 usage；按 ``message.id`` 去重，否则输入会被重复累加。
            usage_id = str(msg.get("id") or ev.get("uuid") or "")
            usage_key = (parent, usage_id)
            if not usage_id or usage_key not in seen_usage_keys:
                if usage_id:
                    seen_usage_keys.add(usage_key)
                _add_usage(side_usage.setdefault(parent, _blank_usage())
                           if parent else main_usage, msg.get("usage") or {})
            for block in msg.get("content") or []:
                if not isinstance(block, dict):
                    continue
                btype = str(block.get("type") or "")
                if btype == "text":
                    txt = str(block.get("text") or "")
                    if txt.strip():
                        (side_texts.setdefault(parent, []) if parent
                         else main_texts).append(txt)
                elif btype in ("thinking", "redacted_thinking"):
                    # thinking 块的正文在 ``thinking`` 键；redacted_thinking 只有密文，
                    # 没有可读正文——如实记一个占位，别凭空补文本。
                    txt = str(block.get("thinking") or block.get("text") or "")
                    if btype == "redacted_thinking" and not txt:
                        txt = "（redacted_thinking：服务端只回密文，无可读正文）"
                    (side_thinking.setdefault(parent, []) if parent
                     else main_thinking).append(txt)
                elif btype == "tool_use":
                    tid = str(block.get("id") or f"anon_{len(items)}")
                    call = {
                        "name": str(block.get("name") or "?"),
                        "args": _jsonify(block.get("input")),
                        "result": "",
                        "error": "",
                        "status": "",
                        # 保留原始 item 类型，与另两个平台的明细表口径一致。
                        "item_type": "tool_use",
                        "id": tid,
                        #: 归属：空串 = 主 Agent；非空 = 该 id 的子 Agent 旁支。
                        "parent_tool_use_id": parent,
                    }
                    items[tid] = call
                    if call["name"].strip().lower() == "todowrite":
                        todos = (block.get("input") or {}).get("todos")
                        if isinstance(todos, list):
                            todo_snapshots.append(todos)
            continue

        # ---------------- user（工具回包） ----------------
        if etype == "user":
            msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
            for block in msg.get("content") or []:
                if not isinstance(block, dict):
                    continue
                if str(block.get("type") or "") != "tool_result":
                    continue
                call = items.get(str(block.get("tool_use_id") or ""))
                if call is None:
                    continue
                call["result"] = _text_of_content(block.get("content"))
                err = _tool_error_text(block)
                if err:
                    call["error"] = err
                    call["status"] = "failed"
                elif not call["status"]:
                    call["status"] = "completed"
            continue

        # ---------------- result ----------------
        if etype == "result":
            sub = str(ev.get("subtype") or "")
            results.append({
                "subtype": sub,
                "is_error": bool(ev.get("is_error")),
                "num_turns": ev.get("num_turns"),
                "duration_ms": ev.get("duration_ms"),
                "duration_api_ms": ev.get("duration_api_ms"),
                "total_cost_usd": ev.get("total_cost_usd"),
                "permission_denials": list(ev.get("permission_denials") or []),
                "stop_reason": ev.get("stop_reason"),
            })
            if isinstance(ev.get("usage"), dict) and ev["usage"]:
                result_usages.append(ev["usage"])
            mu = ev.get("modelUsage")
            if isinstance(mu, dict):
                for k in mu:
                    if k and k not in model_usage_keys:
                        model_usage_keys.append(str(k))
            if ev.get("is_error") or sub.startswith("error"):
                detail = str(ev.get("result") or "").strip()[:500]
                errors.append(
                    "result 以错误态结束（subtype=%s%s）%s"
                    % (sub, ", is_error=true" if ev.get("is_error") else "",
                       f"：{detail}" if detail else "")
                )
            continue

        # ---------------- 其他（stream_event / attachment / …） ----------------
        # 默认不打开 --include-partial-messages，所以 stream_event 正常不会出现；
        # 出现也不解析（增量块会在按块累计时重复计数），只进直方图。
        continue

    tool_calls = list(items.values())

    assistant_usage = _finalize_usage(main_usage)
    result_usage = None
    if result_usages:
        acc = _blank_usage()
        for u in result_usages:
            _add_usage(acc, u)
        candidate = _finalize_usage(acc)
        if any(candidate[k] for k in ("input_tokens", "cached_input_tokens",
                                      "cache_write_input_tokens", "output_tokens")):
            result_usage = candidate
    # ``result.usage`` 是 Claude Code 最终的累计口径；2.1.318 的 assistant 消息
    # 只带请求侧 input、output 恒为 0（思考/正文还各发一条同 id 事件），不能再用
    # 它当主口径。没有 result 事件时（进程被杀等）才退回去重后的 assistant 累加。
    usage = result_usage or assistant_usage
    usage_source = "result" if result_usage is not None else "assistant"
    final_output = main_texts[-1] if main_texts else ""
    if not final_output:
        # 没拿到主链路 assistant 文本时，退回 result 事件的 ``result`` 字段
        # （`-p` 的文本输出就是它）——但别把它当主口径，只在空的时候补。
        tail_text = ""
        for ev in reversed(events):
            if isinstance(ev, dict) and ev.get("type") == "result":
                tail_text = str(ev.get("result") or "")
                break
        final_output = tail_text

    # 子 Agent 的旁支记账：按父工具调用 id 归拢，供 collect_subagents 取用。
    sidechain: dict[str, dict] = {}
    for tid, u in side_usage.items():
        if tid:
            sidechain.setdefault(tid, {})["usage"] = u
    for tid, texts in side_texts.items():
        if tid:
            sidechain.setdefault(tid, {})["texts"] = texts
    for tid, texts in side_thinking.items():
        if tid:
            sidechain.setdefault(tid, {})["thinking"] = texts
    for call in tool_calls:
        p = call.get("parent_tool_use_id") or ""
        if p:
            sidechain.setdefault(p, {}).setdefault("tool_calls", []).append(call)

    #: 顶层告警：hook 失败 + 网关重试。都是「如实披露」项，靠 BENIGN_ITEM_ERRORS
    #: 决定要不要参与「错误终止」判定。
    warn: list[str] = []
    if retries:
        warn.append(
            "网关重试 %d 次（末次 attempt=%s/%s，delay=%sms，error=%s）"
            % (len(retries), retries[-1].get("attempt"), retries[-1].get("max"),
               retries[-1].get("delay_ms"), retries[-1].get("error") or "unknown")
        )
    warn.extend(hook_errors)

    # 实跑模型的两个信源。**主信源是 assistant 消息的 message.model**——那是 API
    # 响应体里服务端真正路由到的那个名字（本机实测 ``deepseek-v4-1-flash-260910``）。
    # ``result.modelUsage`` 的键只作兜底：实测 2.1.260 下它就等于**请求侧**的名字
    # （配置里声明的 ``ANTHROPIC_MODEL`` / ``--model`` 的映射结果，本机 =
    # ``deepseek-v4.1-flash-huoshan``），拿它当主口径等于把「声明」写进「模型」列。
    observed = message_models[0] if message_models else ""
    if not observed and model_usage_keys:
        observed = model_usage_keys[0]

    return {
        "session_id": session_id,
        "init": init,
        "usage": usage,
        "usage_source": usage_source,
        "assistant_usage": assistant_usage,
        "result_usage": result_usage,
        #: 每个 result 事件自报的累计 usage（诊断用；正常与 `usage` 口径一致，
        #: 但**含子 Agent 的 API 调用**，所以只当兜底/对账，不当主口径）。
        "result_usages": result_usages,
        "results": results,
        "turn_count": sum(int(r.get("num_turns") or 0) for r in results) or len(main_texts),
        "tool_calls": tool_calls,
        "final_output": final_output,
        "errors": warn + errors,
        "item_types": [t.get("name") for t in tool_calls],
        "reasoning": [{"step": "", "text": t} for t in main_thinking],
        "todo_items": _todos_of(todo_snapshots[-1] if todo_snapshots else []),
        "plan_snapshots": len(todo_snapshots),
        "_todo_snapshots": todo_snapshots,
        "_sidechain": sidechain,
        "_unknown_types": sorted(set(unknown)),
        "_observed_model": observed,
        "_observed_model_keys": model_usage_keys,
        "_message_models": message_models,
        "_init": init,
        "_retries": retries,
    }


def extract_skills(events: list[dict], tool_calls: list[dict]) -> list[str]:
    """提取「真正被调用」的 skill 名。

    判定依据是硬证据，逐条列清（前三条是 Claude Code 特有的）：

      ① ``Skill`` 工具被调用，且入参里给出 skill 名（``{"skill": "stock-analysis"}``）。
         这是**最硬的证据**：工具真的执行了。
      ② 事件流里出现显式归属字段 ``attributionSkill`` / ``skill_name`` /
         ``skill_id`` / ``skill_scope``（``attributionSkill`` 是 Claude Code 给
         每次工具调用打的「是哪个 skill 产生的」标记）。
      ③ 工具调用参数里出现读 skills 目录的路径（…/skills/<name>/… 或
         <name>/SKILL.md）。
      ④ ``Skill`` 工具入参里能扫到 skill slug（入参键名随版本/插件变，
         这算兜底，但仍然是「工具真被调用」这一硬前提下的兜底）。

    仅被正文提到的 skill 不算「调用」，走 extract_mentioned_skills 单列。
    """
    found: list[str] = []

    def add(v):
        s = str(v).strip().strip("`'\"")
        if s and s not in found:
            found.append(s)

    # ② 显式归属字段
    for path, val in walk(events):
        key = path.rsplit("/", 1)[-1].lower()
        if key in ("skill_name", "skill_id", "skill_scope", "attributionskill") \
                and isinstance(val, str):
            add(val)

    for tc in tool_calls:
        args = tc.get("args") or ""
        name = str(tc.get("name") or "").strip().lower()
        # ①④ Skill 工具真被调用
        if name in SKILL_TOOL_NAMES:
            try:
                payload = json.loads(args) if args.strip().startswith("{") else {}
            except (ValueError, TypeError):
                payload = {}
            hit = False
            if isinstance(payload, dict):
                for k in SKILL_ARG_KEYS:
                    v = payload.get(k)
                    if isinstance(v, str) and v.strip():
                        # ``command`` 形态是 "/stock-analysis …"，取首段。
                        add(v.strip().split()[0].lstrip("/") if k == "command" else v)
                        hit = True
            if not hit:
                for m in SKILL_NAME_RE.findall(args):
                    add(m.strip("-").lower())
        # ③ 路径证据（任何工具都算：Skill 之外的读文件路径也是硬证据）
        for m in SKILL_PATH_RE.finditer(args):
            add(m.group(1))
        for m in SKILL_FILE_RE.finditer(args):
            add(m.group(1))

    return found


def extract_mentioned_skills(events: list[dict]) -> list[str]:
    """从 agent 正文/推理里扫出被「提到」的 skill 名。

    这些不代表真的加载执行了该 skill（另两个平台实测就是只把候选技能列给用户挑、
    并未执行），所以单独一列，避免和「调用 Skill 名」混淆。
    """
    found: list[str] = []
    for ev in events:
        if not isinstance(ev, dict) or ev.get("type") != "assistant":
            continue
        msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
        for block in msg.get("content") or []:
            if not isinstance(block, dict) or block.get("type") not in ("text", "thinking"):
                continue
            text = str(block.get("text") or block.get("thinking") or "")
            for m in SKILL_NAME_RE.findall(text):
                n = m.strip("-").lower()
                if n and n not in found:
                    found.append(n)
    return found


def extract_subagents(events: list[dict], tool_calls: list[dict]) -> tuple[list[str], list[str], int]:
    """提取子 Agent 的输入/输出，以及「派生类调用」的命中次数。

    只有确证派生了业务子 Agent 才会填这两列：``Task``/``Agent`` 工具被调用且回包里
    带 ``agentId``（Claude Code 的 ``AgentOutput``）。**返回的第三个数是宽正则
    （AGENT_TOOL_RE）命中次数**，不是子 Agent 数——调用方拿它与「确证的子会话数」比，
    多出来的记一笔告警（派生失败 / 还没落 usage），而不是折算成子会话。

    早期 codex 版把主会话自己的 user/assistant 消息填进来是错的，这里同样不做。
    """
    ins: list[str] = []
    outs: list[str] = []
    hits = 0

    for tc in tool_calls:
        name = str(tc.get("name") or "")
        if AGENT_TOOL_RE.search(name):
            hits += 1
        if name.strip().lower() not in SUBAGENT_TOOL_NAMES:
            continue
        # 确证要 agentId；拿不到就不能算子 Agent（见 docstring）。
        info = _agent_output_of(tc) or {}
        if not info:
            continue
        if tc.get("args"):
            ins.append(f"[{name}] {_subagent_prompt(info, tc)}")
        out = _subagent_output_text(info)
        if out:
            outs.append(f"[{name}] {out}")

    for path, val in walk(events):
        key = path.rsplit("/", 1)[-1].lower()
        if key in ("subagent_input", "agent_input") and val:
            ins.append(_jsonify(val))
        elif key in ("subagent_output", "agent_output") and val:
            outs.append(_jsonify(val))

    return (ins, outs, hits) if (ins or outs) else ([], [], hits)


def _parse_json_blob(text):
    """从工具回包/入参的文本里解析出 JSON 对象，失败返回 None。

    Task/Agent 工具的回包是 ``AgentOutput`` 的 JSON；有的版本包在 ```json 围栏里，
    有的直接给纯 JSON，还有的会在前面再加一段人话。先直接 ``json.loads``，失败则在
    第一个 ``{`` 到最后一个 ``}`` 之间再试一次。
    """
    if not isinstance(text, str) or not text.strip():
        return None
    s = text.strip()
    try:
        return json.loads(s)
    except ValueError:
        pass
    i, j = s.find("{"), s.rfind("}")
    if 0 <= i < j:
        try:
            return json.loads(s[i:j + 1])
        except ValueError:
            return None
    return None


def _agent_output_of(tc: dict) -> dict | None:
    """把一次 Task/Agent 工具调用的回包解析成 ``AgentOutput``。

    拿不到 ``agentId`` 就返回 None——那说明这次派生**没有确证**（调用失败、
    或版本换了字段名），调用方按「派生类调用命中但未确证」记告警，不折算成子会话。
    """
    for src in (tc.get("result"), tc.get("error")):
        info = _parse_json_blob(src)
        if isinstance(info, dict) and (info.get("agentId") or info.get("agent_id")):
            return info
    return None


def _subagent_prompt(info: dict, tc: dict) -> str:
    """子 Agent 的任务描述：优先用回包里的 ``prompt``，退回调用入参。"""
    p = info.get("prompt")
    if isinstance(p, str) and p.strip():
        return p
    payload = _parse_json_blob(tc.get("args"))
    if isinstance(payload, dict):
        return str(payload.get("prompt") or payload.get("description") or "")
    return ""


def _subagent_output_text(info: dict) -> str:
    """子 Agent 的最终产出文本：``content[].text`` 拼接，退回 ``result``。"""
    content = info.get("content")
    if isinstance(content, list):
        parts = [str(c.get("text") or "") for c in content if isinstance(c, dict)]
        txt = "\n".join(x for x in parts if x.strip())
        if txt.strip():
            return txt
    for key in ("result", "summary", "output"):
        v = info.get(key)
        if isinstance(v, str) and v.strip():
            return v
    return ""


def _subagent_usage(info: dict, side: dict) -> dict:
    """子 Agent 的 token 用量：优先 ``AgentOutput.usage``（权威），退回旁支累加。

    ``AgentOutput.usage`` 是 Claude Code 自己给这次子 Agent 归集的总量，与
    ``子Agent明细`` 表的语义一致。旁支累加（``--forward-subagent-text`` 转发出来的
    那些 assistant 消息）是**同一批 API 调用**的另一种记账，所以只在权威值缺失时用
    （典型是 ``status == "async_launched"``：后台派发，回包里还没有用量）。
    """
    u = info.get("usage") if isinstance(info.get("usage"), dict) else {}
    acc = _blank_usage()
    _add_usage(acc, u)
    if not (acc["input_tokens"] or acc["output_tokens"]):
        _add_usage(acc, (side or {}).get("usage") or {})
    out = _finalize_usage(acc)
    # AgentOutput 顶层还有 totalTokens/totalToolUseCount/totalDurationMs 三个汇总值；
    # totalTokens 与 usage 分项不一定逐项对齐，取两者较大值，避免少算。
    try:
        total = int(info.get("totalTokens") or 0)
    except (TypeError, ValueError):
        total = 0
    out["total_tokens"] = max(out["total_tokens"], total)
    return out


def collect_subagents(info: dict) -> list[dict]:
    """把本次运行**确证**的子 Agent 收成结构化列表（token / 工具 / skill / 思考）。

    与 codex 版 ``collect_subagents(thread_id, t0, t1)`` 的差别：Claude Code 的子
    Agent 不是独立 thread / rollout 文件，而是**同进程内的一次 ``Task``/``Agent``
    工具调用**。所以「确证」的判据是回包里的 ``agentId``，而不是 session_meta 里的
    ``parent_thread_id``；同一份 ``AgentOutput`` 还直接带着这次子会话的用量、
    工具计数与产出，比 codex 靠子 rollout 反推更省事。

    提取逻辑只此一份：``build_row`` 与离线回填都调它，避免两处漂移。
    """
    items: list[dict] = []
    sidechain = info.get("_sidechain") or {}
    for n, tc in enumerate(info.get("tool_calls") or [], start=1):
        if str(tc.get("name") or "").strip().lower() not in SUBAGENT_TOOL_NAMES:
            continue
        out = _agent_output_of(tc)
        if not out:
            continue
        tid = str(tc.get("id") or f"task{n}")
        side = sidechain.get(tid) or {}
        label = str(out.get("agentType") or out.get("agent_type") or "")
        if not label:
            payload = _parse_json_blob(tc.get("args"))
            label = str((payload or {}).get("description") or "") if isinstance(payload, dict) else ""
        calls = list(side.get("tool_calls") or [])
        thinking = list(side.get("thinking") or [])
        texts = list(side.get("texts") or [])
        secs = None
        try:
            if out.get("totalDurationMs") is not None:
                secs = float(out["totalDurationMs"]) / 1000.0
        except (TypeError, ValueError):
            secs = None
        items.append({
            "key": str(out.get("agentId") or out.get("agent_id") or tid),
            # codex 版这一列放 rollout 文件名；Claude Code 没有独立文件，放工具调用 id
            # （它才是「子会话」在这份 trace 里的唯一标识），另附子 Agent 自己的 id。
            "file": tid,
            "label": label,
            "status": str(out.get("status") or tc.get("status") or ""),
            "seconds": secs,
            "usage": _subagent_usage(out, side),
            "tool_calls": calls,
            "skills": extract_skills([], calls),
            "final_output": _subagent_output_text(out)[-4000:],
            "reasoning": [{"step": "", "text": t} for t in thinking],
            "reasoning_chars": sum(len(t) for t in thinking),
            "inputs": [_subagent_prompt(out, tc)],
            "outputs": texts[-3:] or ([_subagent_output_text(out)] if _subagent_output_text(out) else []),
            #: 模型（`AgentOutput.resolvedModel`）。与主会话同口径：**服务端回报值**，
            #: 取不到就空着，绝不回填配置声明值。
            "model": str(out.get("resolvedModel") or out.get("model") or ""),
            #: 子 Agent 的逐次工具调用计数（回包自报）。与 `tool_calls` 的长度可能不等：
            #: 后台派发或旁支未转发时为 0，但计数非 0——那说明「工具调用明细」是缺采的，
            #: 不是「没调用」，如实留证。
            "tool_use_count": out.get("totalToolUseCount"),
        })
    return items


def subagent_totals(items: list[dict]) -> dict:
    """子 Agent 的数值汇总，供汇总表的 Token / 工具 / 耗时列。

    ``usage`` 取自 ``AgentOutput.usage``（Claude Code 给这次子 Agent 归集的总量，
    ``_subagent_usage`` 已按此口径取值），不是末次单次调用——两者差一个数量级。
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
# ---------------------------------------------------------------------------
# 过程轨迹抽取（思考 / 计划 / 审批）
# ---------------------------------------------------------------------------
# 汇总表只放摘要（块数、字符数、项数），全文落 PROCESS_SHEET。三个平台各自
# 归一化成同一套 process block：{"kind", "seq", "step", "text", "status"}。

#: 计划类工具。Claude Code 的计划载体是 ``TodoWrite``（结构化、带 status），
#: ``EnterPlanMode``/``ExitPlanMode`` 是「要不要进 plan 模式」的开关、不是计划本身，
#: 所以只把它们当「计划来源」的旁证，不当计划项。正则保留 codex 版那几个词，
#: 是为了兼容插件里可能重新封装的 plan/todo 工具。
PLAN_TOOL_RE = re.compile(r"(^|[_\-. ])(plan|todo|task_list|update_plan|todowrite)([_\-.]|$)",
                          re.I)


def extract_plan(tool_calls: list[dict], todo_items: list[dict],
                 snapshots: int = 0) -> dict:
    """归一化「计划」产物。

    优先用 ``TodoWrite`` 的快照（结构化、带状态）；没有就退回 plan 类工具调用的
    参数原文。都没有就是没有——source="none"，不猜。

    ``snapshots`` 是计划被**写入的次数**：它决定 ``status`` 可不可信（只写过一次的
    计划，其 pending 往往只是「还没回头更新」，而不是「没做」）。所以这里必须
    把快照数原样带出来，不能固定成 1。
    """
    if todo_items:
        return {"source": "claude_todowrite", "has_plan": True,
                "items": todo_items, "snapshots": max(int(snapshots or 0), 1)}
    hits = [tc for tc in tool_calls if PLAN_TOOL_RE.search(tc.get("name") or "")]
    if hits:
        return {"source": "claude_tool_call", "has_plan": True,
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


#: 权限被拒时事件流里的原话（兜底判据）。
#: 实测报文：`Claude requested permissions to use <tool>, but you haven't granted it yet.`
DENIAL_MARKERS = (
    "haven't granted it yet",
    "requested permissions to use",
    "requires approval",
    "permission_denials",
)


def extract_approvals(info: dict) -> list[dict]:
    """本题的「审批」记录。

    Claude Code 的权威清单是 ``result`` 事件里的 ``permission_denials``（服务端/客户端
    自己记的被拒调用）。事件流里的
    ``Claude requested permissions to use X, but you haven't granted it yet.`` 是兜底：
    两者取并集并按工具名去重，避免「拒绝发生在 result 之前、进程被杀没写成 result」
    这种半边证据丢失。

    返回的每条形如 ``{"seq", "tool", "reason", "id"}``，供 ``build_process_blocks``
    直接落 PROCESS_SHEET（内容格式 ``工具名 | 原因``，状态列存 id——这是 reader
    ``runlog.approvals_of()`` 的解析约定，不能改）。
    """
    found: list[dict] = []
    seen: set[str] = set()

    def add(tool, reason, ident=""):
        key = f"{tool}|{reason}"
        if key in seen:
            return
        seen.add(key)
        found.append({"seq": len(found) + 1, "tool": str(tool or "").strip(),
                      "reason": str(reason or "").strip(), "id": str(ident or "")})

    for res in info.get("results") or []:
        for d in res.get("permission_denials") or []:
            if isinstance(d, dict):
                tool = (d.get("tool_name") or d.get("toolName") or d.get("tool")
                        or d.get("name") or "")
                reason = (d.get("reason") or d.get("message") or d.get("decision_reason")
                          or d.get("decisionReason") or "")
                ident = (d.get("tool_use_id") or d.get("toolUseId") or d.get("id") or "")
                add(tool, reason or "权限被拒（permission_denials）", ident)
            else:
                add("", _jsonify(d), "")

    for tc in info.get("tool_calls") or []:
        blob = f"{tc.get('error') or ''} {tc.get('result') or ''}"
        low = blob.lower()
        if any(m in low for m in DENIAL_MARKERS):
            add(tc.get("name"), blob.strip().splitlines()[0][:300] if blob.strip() else "权限被拒",
                tc.get("id") or "")

    return found


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 会话取证（实跑模型 / 会话库 / 服务端回执）
# ---------------------------------------------------------------------------
# 与 codex 版的关键差别：Claude Code **不把会话写成独立 rollout 文件**给外部读，
# 子会话也不是独立 thread。所以这里没有 find_rollout / parse_rollout 那一套；
# 「实跑模型」直接取 classify_items() 已经从事件流里抽出的服务端回报值，
# 「会话库」只在「诊断」表里挂一条 transcript 路径供人工复核。


def observed_model(info: dict) -> str:
    """本次实际跑在哪个模型上——**服务端回报的观测值**，取不到就留空。

    两个信源（都在我们自己落的 ``qNN.jsonl`` 里，不依赖任何外部文件）：

    ① ``assistant`` 消息的 ``message.model``：API 响应体里的 model 字段。这是
       服务端**真正路由到**的那个模型名，最权威（本机实测 =
       ``deepseek-v4-1-flash-260910``）；取第一条父会话 assistant 消息的值。
    ② ``result.modelUsage`` 的键，只在 ① 一条都没收到时兜底。它的键是**请求侧**
       的名字（配置里声明的 ``ANTHROPIC_MODEL`` / ``--model`` 的映射结果，本机 =
       ``deepseek-v4.1-flash-huoshan``），当主口径就等于把声明当观测；多模型
       回退时会同时出现多个键，取第一个＝主模型。

    两处都没有就返回空串。**刻意不回退到 ``--model`` / settings.json 里的
    ``ANTHROPIC_MODEL``**：那是「配置声明要跑什么」，写进「模型」列等于把声明伪装成
    观测，``_control_conditions()`` 的一致性核对就永远报不出来。实测两者确实会不同
    （请求 ``deepseek-v4.1-flash-huoshan``、响应回报 ``deepseek-v4-1-flash-260910``），
    所以这条区分有实际后果。
    """
    return str(info.get("_observed_model") or "").strip()


def observed_model_source(info: dict) -> str:
    """「模型」列取自哪个信源——写进诊断表，便于复核时知道可信度。

    顺序必须与 ``classify_items`` 里挑 ``_observed_model`` 的顺序一致（API 响应的
    ``message.model`` 优先、``modelUsage`` 键兜底），否则「模型」列与「模型信源」
    列会互相打架，复核时反而更迷惑。
    """
    if info.get("_message_models"):
        return "assistant.message.model"
    if info.get("_observed_model_keys"):
        return "result.modelUsage"
    return ""


def session_evidence(rec: dict, info: dict) -> dict:
    """把「诊断」表要用的取证信息收成一份。

    这些字段都不参与打分，只回答「这题的采集过程本身可信吗」：
    init 里的权限模式/工具/MCP 是否如预期、网关重试了几次、
    ``result.permission_denials`` 记了几条、事件流里有没有我们不认识的类型
    （新版本新增事件的早期信号）、以及 Claude Code 自己那份 transcript 的路径。
    """
    results = info.get("results") or []
    ev: dict = {
        "transcript": find_session_transcript(rec.get("thread_id") or "") or "",
        "init": info.get("_init") or {},
        "permission_denials": sum(len(r.get("permission_denials") or []) for r in results),
        "retries": len(info.get("_retries") or []),
        "unknown_types": list(info.get("_unknown_types") or []),
        "result_subtypes": [str(r.get("subtype") or "") for r in results],
        "num_turns": sum(int(r.get("num_turns") or 0) for r in results),
        "total_cost_usd": round(sum(float(r.get("total_cost_usd") or 0.0)
                                    for r in results), 6),
        "model_source": observed_model_source(info),
        #: 两处模型证据并排留证（都原样，不归一化）：API 响应里的名字是服务端真正
        #: 路由到的，modelUsage 的键是请求侧的。两者不同时，「声明 vs 观测」的差异
        #: 一眼可见，不必回原始事件流里翻。
        "model_evidence": "；".join(
            x for x in (
                "assistant=" + ",".join(info.get("_message_models") or []),
                "modelUsage=" + ",".join(info.get("_observed_model_keys") or []),
            ) if not x.endswith("=")
        ),
        "result_usage": (info.get("result_usages") or [{}])[-1],
        "model_requested": rec.get("model_requested") or "",
    }
    return ev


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
        # 跳过 harness 自身产生的目录。`.claude` 要排掉：Claude Code 会在工作目录
        # 下写 settings.local.json / 缓存之类，那是 harness 的运行痕迹不是本题产物。
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", ".codex", ".claude")]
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
    # 实跑模型（后加）。**观测值**：取自服务端在本次会话响应里回报的模型
    # （``assistant.message.model`` → `result.modelUsage` 的键兜底，见 `observed_model`），
    # 来源写进「诊断」表的「模型信源」列。取不到就留空，绝不回填 --model / settings.json
    # 的配置声明值冒充观测值。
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
    # 数据已经在 row["_subagents"][*]["tool_calls"] 里（子 Agent 的旁支消息按
    # parent_tool_use_id 配对，与主会话 classify_items 同一口径），这张表只是把它落盘——之前只写了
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
    # 列与另两个平台**不同**（各平台能取到的旁证不一样），所以表头必须逐字节
    # 一致才允许跨平台合并：`pipeline._merge_shards()` 会校验表头，混并会被拦下。
    ws3 = wb.create_sheet("诊断")
    diag_cols = [
        ("序号", 6), ("问题", 40), ("事件类型直方图", 60),
        ("解析失败行", 40), ("stderr 摘要", 70), ("session transcript", 50),
        ("权限模式", 12), ("工具数", 8), ("MCP server", 30),
        ("网关重试", 10), ("权限被拒数", 12), ("result 子类型", 30),
        ("模型信源", 22), ("请求模型", 34), ("模型证据", 44), ("未知事件类型", 26),
        ("result 累计用量", 40),
    ]
    for c, (title, width) in enumerate(diag_cols, start=1):
        cell = ws3.cell(row=1, column=c, value=title)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER
        ws3.column_dimensions[get_column_letter(c)].width = width
    for r, row in enumerate(rows, start=2):
        ev = row.get("_evidence") or {}
        init = ev.get("init") or {}
        vals = [
            row["序号"],
            row["问题"][:200],
            json.dumps(row.get("_histogram", {}), ensure_ascii=False),
            "\n".join(row.get("_bad_lines", []))[:2000],
            row.get("_stderr", "")[:3000],
            ev.get("transcript", ""),
            init.get("permissionMode", ""),
            len(init.get("tools") or []),
            json.dumps(init.get("mcp_servers") or [], ensure_ascii=False)[:500],
            ev.get("retries", 0),
            ev.get("permission_denials", 0),
            "、".join(ev.get("result_subtypes") or []),
            ev.get("model_source", ""),
            #: 请求时用的模型（配置声明值）。与「汇总」表的「模型」列并排看，
            #: 就能发现「声明要跑的」和「服务端实际回报的」是不是同一个。
            ev.get("model_requested", ""),
            ev.get("model_evidence", ""),
            "、".join(ev.get("unknown_types") or []),
            json.dumps(ev.get("result_usage") or {}, ensure_ascii=False)[:400],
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

    # 过程轨迹：推理全文 / 计划 / 审批。Claude Code 三样都采得到（审批见
    # extract_approvals：权限被拒是这台机器上最常见的失败模式，必须单列）。
    reasoning = [{"step": b.get("step") or "", "text": unmojibake(b.get("text") or "")}
                 for b in info.get("reasoning") or []]
    plan = extract_plan(tool_calls, info.get("todo_items") or [],
                        info.get("plan_snapshots") or 0)
    approvals = extract_approvals(info)
    process_blocks = build_process_blocks(reasoning, plan, approvals)

    # 乱码还原：Agent 用 CP936 读 UTF-8 文件会把中文读成 鍩轰爮 这类乱码
    for tc in tool_calls:
        tc["args"] = unmojibake(tc["args"])
        tc["result"] = unmojibake(tc["result"])
        tc["error"] = unmojibake(tc["error"])

    # 子 Agent：确证判据是 Task/Agent 工具回包里的 agentId（见 collect_subagents）。
    # 把子会话的 token / 工具 / skill 一并收下来——不单列的话，效率预算只算父会话，
    # 用并行子 Agent 的回合会显得更省（codex 版实测子会话消耗可达父会话两倍多）。
    sub_items = collect_subagents(info)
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

    # ``result.usage`` 是全会话总量（含子 Agent）；报告要靠父/子分列计价，
    # 所以在这里扣掉子 Agent 的用量。2.1.318 的 assistant usage 已不可靠
    # （见 classify_items），不能再按旧逻辑以它为主口径。
    usage = dict(info["usage"])
    usage_note = ""
    if info.get("usage_source") == "result" and sub_items:
        sub_acc = _blank_usage()
        for it in sub_items:
            _add_usage(sub_acc, it.get("usage") or {})
        sub_usage = _finalize_usage(sub_acc)
        if usage["total_tokens"] >= sub_usage["total_tokens"]:
            usage = _subtract_usage(usage, sub_usage)
        else:
            usage_note = ("⚠ result.usage 小于子Agent用量，父会话 Token 无法拆分；"
                          "本格按全会话总量记，避免出现负数")
    elif not (usage["input_tokens"] or usage["output_tokens"]):
        # 兜底：没有 result 事件（进程被杀等）且 assistant 也没记到用量。
        rr = info.get("result_usages") or []
        if rr:
            acc = _blank_usage()
            for u in rr:
                _add_usage(acc, u)
            usage = _finalize_usage(acc)

    # 审批拦截检测（本次采集最常见的失败模式，单独标出）
    err_msgs = list(info["errors"])
    if usage_note:
        err_msgs.append(usage_note)
    if rec["spawn_error"]:
        err_msgs.insert(0, rec["spawn_error"])
    if rec.get("attempts", 1) > 1:
        err_msgs.insert(0, f"⚠ 本题经历 {rec['attempts']} 次尝试；"
                           f"前 {rec['attempts'] - 1} 次因网关瞬时故障作废"
                           f"（失败现场留档于 q{rec['idx']:02d}.attempt*.jsonl）")
    denied = [a["tool"] for a in approvals if a["tool"]]
    # 派生类工具调用多于确证的子会话，说明有派生失败或回包里没带 agentId，
    # 记一笔而不是静默按子会话数报。
    if spawn_hits > len(sub_items):
        err_msgs.append(
            f"⚠ 检测到 {spawn_hits} 次派生类工具调用，但只确证 {len(sub_items)} 个子会话"
            f"（没有 agentId 的派生不算确证，见 collect_subagents）"
        )
    if approvals:
        err_msgs.append("⚠ 以下工具因审批策略被拒绝（默认策略只放行指定 MCP server，"
                        "可用 --approval bypass 全量放行）："
                        + "、".join(dict.fromkeys(denied or ["（未记到工具名）"])))

    # 状态
    if rec["spawn_error"]:
        status = "启动失败"
    elif rec["timed_out"]:
        status = "超时"
    elif rec.get("stalled"):
        # 无进展 ≠ 超时：超时是「用满了钟表窗口」，无进展是「进程还活着但事件流
        # 不再动、也没有在途工具」。两者分开写是刻意的——报告里前者可以按
        # 「跑得慢」读，后者只能按「卡住了」读（见 ``pipeline._BAD_STATUS_TOKENS``）。
        status = "无进展"
        err_msgs.append(
            f"⏹ 判无进展收工（{rec.get('stall_why') or '事件流静默'}）：进程已按进程树"
            "终止。这一格的时间窗与另外两个平台不可比，用时/轮次类指标按不可信读。")
    elif rec["returncode"] != 0 and model_config_fault(rec):
        # 与「跑挂了」分开：跑批配置问题（模型名钉错 / 没权限）不是平台答不出来，
        # 补跑侧据此不把它记进失败口径、也不整题重发（见 metrics.status_is_config_fault）。
        status = "配置错误(模型不可用)"
        err_msgs.append(
            "⛔ 钉住的模型网关不认（unrecognized_model）：这不是作答失败，是跑批配置问题。"
            "请核对 harness_config.toml 的 [models.gold].pin（留空=用 Claude Code 自己的"
            "默认模型）或 --model 传的值，不要靠重跑解决。")
    elif rec["returncode"] != 0:
        status = f"异常退出({rec['returncode']})"
    elif approvals:
        status = "完成(工具被拦)"
    elif stuck_on_clarification(info):
        # 自动续答轮次用尽后仍在向用户提问，说明这题没跑完
        status = "未完成(停在确认)"
        err_msgs.append("⚠ 最终输出仍是向用户的澄清提问（或 AskUserQuestion 未收口），"
                        "自动续答轮次已用尽；可调大 --max-followups 或改 --reply 再跑")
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
        "Thread ID": info["session_id"] or rec.get("thread_id") or "",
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
        "审批": numbered([f"{a['tool']} | {a['reason']}" if a["tool"] else a["reason"]
                          for a in approvals]),
        # 子 Agent：计数以确证拿到 agentId 的子会话为准；没有就整列留空并让
        # 「子Agent数」为 0，而不是填一串 0 让人以为采到了零消耗。
        "子Agent数": len(sub_items),
        "子AgentToken": sub_tot["tokens"]["total"] if sub_items else "",
        "子Agent工具调用数": sub_tot["tool_calls"] if sub_items else "",
        "子AgentSkill": numbered(sorted({s for it in sub_items
                                         for s in (it.get("skills") or [])})) if sub_items else "",
        "子Agent耗时(秒)": (f"{sub_tot['seconds']:.1f}"
                          if sub_items and sub_tot["seconds"] else ""),
        # **观测值**：服务端在响应里回报的模型（见 observed_model 的注释）。
        # 取不到就留空，绝不回填 --model 的配置声明值。
        "模型": observed_model(info),
        "_subagents": sub_items,
        "_tool_calls": tool_calls,
        "_process_blocks": process_blocks,
        "_histogram": histogram,
        "_bad_lines": bad_lines,
        "_stderr": stderr_txt,
        "_evidence": session_evidence(rec, info),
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

    ap = argparse.ArgumentParser(
        description="Claude Code 批量测试集全链路 trace 采集")
    ap.add_argument("--approval", default="mcp-auto", choices=list(APPROVAL_CHOICES),
                    help="审批策略（默认 mcp-auto：只把指定 MCP server 的工具列进允许"
                         "清单，其余审批策略不变）。bypass 会改用 "
                         "--permission-mode bypassPermissions，是显式 opt-in")
    ap.add_argument("--mcp-server", default="gildata",
                    help="mcp-auto / dont-ask 模式下要放行的 MCP server 名（默认 gildata）")
    ap.add_argument("--model", default="",
                    help="模型钉子（传给 --model）。留空 = 用 Claude Code 自己的默认"
                         "（settings.json / ANTHROPIC_MODEL）。注意「汇总」表的「模型」列"
                         "写的是**服务端回报值**，不是这个声明值")
    ap.add_argument("--effort", default="",
                    help="推理档位（传给 --effort：low/medium/high/xhigh/max）。留空 = 不传")
    ap.add_argument("--add-dir", dest="add_dirs", action="append", default=[],
                    help="额外授权 Claude Code 访问的目录（可重复）。跑批时按需给，"
                         "避免它只能读工作目录")
    ap.add_argument("--base-url", default="",
                    help="ANTHROPIC_BASE_URL 覆盖。留空 = 用 Claude Code 自己的配置"
                         "（本机实测：settings.json 里指向内部网关）")
    ap.add_argument("--auth-token", default="",
                    help="ANTHROPIC_AUTH_TOKEN 覆盖。留空 = 用 Claude Code 自己的配置")
    ap.add_argument("--api-key", default="",
                    help="ANTHROPIC_API_KEY 覆盖。留空 = 用 Claude Code 自己的配置")
    ap.add_argument("--timeout", type=int, default=900,
                    help="单题**固定作答窗口**秒数（0 = 不限墙钟，默认 0）。"
                         "与 eval_suite/core/config.TRACE_TIMEOUT_SECONDS 一致；"
                         "0 时死活由 --idle-stall / --inflight-stall 两道活性闸判")
    ap.add_argument("--idle-stall", type=int, default=0,
                    help="事件流静默多少秒判「无进展」并切停（默认 0 = 关闭；"
                         "跑批侧由 [trace] idle_stall_seconds 传 60）。"
                         "有在途工具调用/会话压缩时不吃这个阈值，见 --inflight-stall")
    ap.add_argument("--inflight-stall", type=int, default=0,
                    help="有在途操作（工具已发出结果未回 / 会话压缩中）时的静默上限秒数"
                         "（默认 0 = 不另设上限；跑批侧传 900）。"
                         "实测成功的 Claude 有过压缩静默 247.6s、Bash 调用静默 118.4s")
    ap.add_argument("--max-followups", type=int, default=2,
                    help="最终输出是澄清提问时，在同一会话内自动续答的最大轮数（默认 2，0=关闭）")
    ap.add_argument("--reply", default="",
                    help="自动续答时发送的答复（默认：按推荐项 1 直接执行）")
    ap.add_argument("--only", default="", help="只跑指定题号，如 1,2,3")
    ap.add_argument("--plan-mode", default="",
                    help="对哪些题开「计划模式」提示词注入。取值：all / none / "
                         "逗号分隔的题号（如 2,4,9）。Claude Code 有真 plan 模式"
                         "（--permission-mode plan），但非交互审批下出不来，所以与 "
                         "codex 版共用提示词模拟；用法见 PLAN_MODE_PREFIX 的注释。默认 none")
    ap.add_argument("--questions", default="", help="外部题目 JSON 文件（字符串数组）")
    ap.add_argument("--questions-xlsx", default="",
                    help="外部题目 xlsx，读表头为 query 的列；"
                         "默认自动查找脚本同目录下的 testset.xlsx（历史名 测试集.xlsx 仍兼容）")
    ap.add_argument("--out", default="", help="输出 xlsx 路径")
    ap.add_argument("--run-dir", default="claude_runs",
                    help="运行目录（默认 claude_runs——刻意与 codex 版的 runs/、"
                         "dsh 版的 dsh_runs/ 分开，免得互相覆盖原始事件流）")
    ap.add_argument("--artifact-dir", default="claude_artifacts",
                    help="产物目录（默认 claude_artifacts）")
    ap.add_argument("--preflight", action="store_true",
                    help="先跑一道探针题验证审批链路是否放行 MCP")
    args = ap.parse_args()

    claude_bin = resolve_claude()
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

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    # 网关/凭据只在显式给了参数时覆盖，其余一律走 Claude Code 自己的配置
    # （settings.json / apiKeyHelper / keychain）。把凭据硬编码进脚本是错的。
    if args.base_url:
        env["ANTHROPIC_BASE_URL"] = args.base_url
    if args.auth_token:
        env["ANTHROPIC_AUTH_TOKEN"] = args.auth_token
    if args.api_key:
        env["ANTHROPIC_API_KEY"] = args.api_key

    print(f"claude   : {claude_bin}")
    print(f"approval : {args.approval}")
    print(f"模型     : {args.model or '（不传 --model，用 Claude Code 默认）'}")
    print(f"测试集   : {source}")
    print(f"run_dir  : {run_dir}")
    if args.add_dirs:
        print(f"add-dir  : {' '.join(args.add_dirs)}")

    # 版本自检：`--verbose` / `--forward-subagent-text` 之类参数在老版本上不存在，
    # 传了直接 "unknown option" 退出，整批会一次都跑不起来。早点报出来。
    try:
        ver = subprocess.run([claude_bin, "--version"], capture_output=True, timeout=60)
        print(f"版本      : {((ver.stdout or b'') + (ver.stderr or b'')).decode('utf-8', 'replace').strip()[:80]}")
    except Exception as exc:
        print(f"  ! 无法获取 --version（{exc}）")

    missing = missing_cli_flags(claude_bin, REQUIRED_CLI_FLAGS)
    if missing:
        print("❌ Claude CLI 缺少跑批必需参数："
              + "、".join(missing)
              + "\n   请检查 Claude Code 版本，或同步更新 approval_flags()/common 参数。")
        return 2
    optional_missing = missing_cli_flags(claude_bin, OPTIONAL_CLI_FLAGS)
    if optional_missing:
        print("⚠ Claude CLI 未声明这些可选参数（只有显式使用时才受影响）："
              + "、".join(optional_missing))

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

    def _run_one(index: int, question: str, *, followups: int, timeout: int) -> dict:
        return run_query(claude_bin, index, question, approval=args.approval,
                         mcp_server=args.mcp_server, timeout=timeout,
                         run_dir=run_dir, base_env=env, model=args.model,
                         max_followups=followups, reply=args.reply or None,
                         plan_mode=index in plan_indices,
                         add_dirs=args.add_dirs,
                         idle_stall=args.idle_stall,
                         inflight_stall=args.inflight_stall)

    if args.preflight:
        print("\n=== 预检：验证审批链路 ===")
        # 预检只是探一次工具链路，不该按「不限墙钟」跑——它没活性闸时也得能自己收口。
        rec = _run_one(0, "恒生电子最新股价", followups=0,
                       timeout=min(args.timeout, 420) if args.timeout else 420)
        events, _ = read_jsonl(rec["events_path"])
        info = classify_items(events)
        calls = info["tool_calls"]
        ok = [t for t in calls if t["status"] == "completed" and not t["error"]]
        failed = [t for t in calls if t["status"] == "failed" or t["error"]]
        init = info.get("_init") or {}
        mcp_state = [
            f"{m.get('name')}={m.get('status')}"
            for m in (init.get("mcp_servers") or []) if isinstance(m, dict)
        ]

        # 注意：不能只看「有没有 requires approval」。Claude Code 会把**没被允许**的
        # 调用一律拒掉——包括「本可以问但没人应答」的那种，报文都是
        # "Claude requested permissions to use X, but you haven't granted it yet."。
        if not ok or failed:
            print("\n❌ 预检失败：取数工具没有成功执行。")
            for t in failed[:3]:
                blob = (t["error"] or t["result"] or "").replace("\n", " ")
                print(f"   - {t['name']} [{t['status']}]: {blob[:220]}")
            print("\n   报 \"haven't granted it yet\" → 该工具不在允许清单里："
                  "\n     ① 名字对不对（--mcp-server 要给 MCP server 名，不是工具名）"
                  "\n     ② MCP server 本身没连上（见下面 init 的 mcp_servers 状态）"
                  "\n     ③ 确实要用全量放行：--approval bypass（显式 opt-in）")
            print(f"\n   init.mcp_servers = {mcp_state or '（空——MCP 一个都没注册）'}")
            return 2
        print(f"\n✅ 预检通过：工具调用 {len(calls)} 次（成功 {len(ok)} 次），"
              f"最终输出 {len(info['final_output'])} 字符。")
        print(f"   init.mcp_servers = {mcp_state or '（空）'}")
        print(f"   原始事件流：{rec['events_path']}")
        return 0

    rows: list[dict] = []
    for i, q in tasks:
        rec: dict = {}
        for attempt in range(1, MAX_ATTEMPTS + 1):
            rec = _run_one(i, q, followups=args.max_followups, timeout=args.timeout)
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
                tag = "⛔ 跑批配置问题（模型名钉错/无权限），不是作答失败" \
                    if model_config_fault(rec) else "! 以错误态终止，但不属瞬时故障，不重试"
                print(f"[q{i:02d}] {tag}：{terminal_error(rec) or '（无详情）'}")
            break
        rows.append(build_row(rec, artifact_root))

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = args.out or os.path.join(base, f"claude_trace_{stamp}.xlsx")
    write_excel(rows, out_path)

    print(f"\n{'=' * 78}")
    print(f"完成 {len(rows)} 题。Excel 已生成：\n  {out_path}")
    print(f"原始事件流：{run_dir}")
    print(f"文件产物  ：{artifact_root}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
