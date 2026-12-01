#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WorkBuddy 批量测试集 · WorkBuddy（CodeBuddy CLI）全链路 Trace 采集脚本
=====================================================================

`codex_trace_eval.py`（codex CLI 版）/ `dsh_trace_eval.py` 等其它 runner 的
**WorkBuddy 版本**：同一套 12 题、同一套 Excel 列与 sheet、同样的澄清续答与产物
收集口径，只是把底层执行器换成**你本地正在运行的 WorkBuddy**。

    题目 → WorkBuddy（= 腾讯 CodeBuddy CLI，跑在本机）
         → 无头模式 `-p --output-format stream-json` 采事件流
         → 读取本地会话 transcript 逐条核对 → 汇总成 Excel

WorkBuddy 是本地 Electron 壳 + 本地 `codebuddy` CLI（agent loop / 工具 / 技能 /
专家 / 系统提示词全在本机），只有**大模型推理**在云端。因此本脚本的驱动入口就是
WorkBuddy 自带的那份 CLI：

    <WorkBuddy 内置 node> <安装目录>/resources/app.asar.unpacked/cli/bin/codebuddy \
        -p "<query>" --output-format stream-json --permission-mode bypassPermissions

**每题都是独立的会话**（每题一次 `-p`，不共享上下文；续答用 `--resume <session_id>`
回到同一会话内追加一轮）。

采集到的列（与另三个脚本逐列对齐，便于横向对比）
------------------------------------------------
序号 / 问题 / 开始时间 / 结束时间 / 总耗时(秒) /
输入Token / 输出Token / 缓存Token(读) / 缓存Token(写) / 推理Token / 总Token /
工具调用数 / 调用工具名 / 工具入参 / 工具返回 /
调用Skill名 / 提及Skill名 / 子Agent输入 / 子Agent输出 /
最终输出 / 产物文件路径 / 状态 / 错误信息 / Thread ID / 轮次 / 原始事件文件

口径（都是实测校准过的）
------------------------------------------------
- **输入Token** = assistant 消息 `usage.input_tokens` 之和（不含缓存命中部分）
- **缓存Token(读/写)** = `cache_read_input_tokens` / `cache_creation_input_tokens`
- **总Token** = 输入 + 输出 + 缓存读 + 缓存写
- **推理Token**：CodeBuddy 的 usage 没有单独字段（思考在 content 的 `thinking`
  块里），恒为 0 —— 与其它 runner 的处理一致，不臆造。
- **Thread ID** = `session_id`（`result` 事件里那个 uuid），语义对位 codex 的
  thread id / dsh 的 session id。
- **轮次** = 本会话实际驱动的用户轮数（首轮 + 澄清续答轮数）。

三种取数后端（`--backend`）
------------------------------------------------
- `cli`（默认）：**自动发题 + 自动收全量 trace** 的主力路径。对每题起一次
  `codebuddy -p --output-format stream-json`（每题一个新会话；澄清提问用
  `--resume <session_id>` 在同一会话内追加一轮），事件流原样落盘，再叠加 CLI
  自己写的会话轨迹，得到与 GUI 会话同口径的完整 trace（工具/思考/Token/子 Agent）。

  **前提：CLI 能拿到模型凭证**。WorkBuddy 桌面端把凭证放在本地 sidecar 通道
  （加密存 `~/.workbuddy/keyblob`），只喂给它自己 spawn 的子进程；从普通终端拉起
  的 CLI 默认会回 `Authentication required`。脚本**不破解任何加密凭证**，而是走
  CLI 本身就认的公开入口，任选其一即可：

    - **免登录（最省事）**：若本机 WorkBuddy 配了内网自定义模型
      （`~/.workbuddy/models.json`，如 `custom-local:deepseek-v4.1-flash-huoshan`），
      直接 `--model custom-local:<id>` 即可，CLI 走该端点、不需要 WorkBuddy 账号；
    - `--auth-token <token>` / 环境变量 `CODEBUDDY_AUTH_TOKEN`
      （Bearer 令牌，优先级最高，直接透传给 CLI）
    - `--api-key <key>` / 环境变量 `CODEBUDDY_API_KEY`
    - 先用 CLI 自带的交互界面登录一次（`codebuddy` → `/login`），
      CLI 会把凭证写进自己的 `~/.codebuddy`，之后本脚本即自动带上。

  另外 `--base-url <url>` / `CODEBUDDY_BASE_URL` 可覆盖模型端点。
  需要联网工具（WebSearch 等）时仍要 WorkBuddy 账号；但 WorkBuddy 自带的金融数据
  等连接器（`~/.workbuddy/mcp.json`）无需账号，脚本默认自动挂上（`--mcp-config`
  可指定、`--no-mcp` 可关）。预检（`--preflight`）会明确告诉你当前属于哪一种状态。
- `transcript`：不驱动任何进程，直接解析**已经写在本机的会话轨迹**，把结果汇成
  同一份 Excel。**不需要凭证、离线可跑**，也是核验 `cli` 取数是否完整的第二位信源。
  轨迹同时会去两处找：
    - `~/.workbuddy/projects/<cwd-slug>/<session_id>.jsonl`（GUI 会话）
    - `~/.codebuddy/projects/<cwd-slug>/<session_id>.jsonl`（CLI 会话）
  `--transcripts auto`（或省略 `--transcripts`）会按修改时间自动发现最近会话，
  不用手工拼路径。
- `gateway`：借 WorkBuddy 本地 `codebuddy --serve` 网关（`127.0.0.1:<port>`，
  公开 `POST /api/v1/runs` + `GET /api/v1/runs/:id/stream`）。

  两条已知边界：网关会新建/复用一个**网关专属会话**（不污染你正在进行的对话）；
  网关密码是主进程内存里的随机串、不落盘，所以**必须自己提供**
  （`--gateway-password` 或 `WORKBUDDY_GATEWAY_PASSWORD` / `CODEBUDDY_GATEWAY_PASSWORD`
  / `WB_GATEWAY_PASSWORD`），端点可用 `--gateway-url` 指定，否则从
  `~/.workbuddy/sessions/*.json` 里发现的存活会话自动取。要做 full-fidelity trace
  评测，仍以 `cli` 或 GUI 会话 + `--backend transcript` 为准。

产物处理
------------------------------------------------
每题在独立工作目录 `<run_dir>/qNN/` 中执行；执行结束后把该目录下**新增/修改的
文件**复制到 `<artifact_dir>/qNN/`，并把绝对路径追加进「最终输出」列。

输出
------------------------------------------------
- `workbuddy_trace_<时间戳>.xlsx`  汇总表（「汇总」「工具调用明细」「思考与计划」
  「子Agent明细」「子Agent工具调用明细」「诊断」六个 sheet）
- `<run_dir>/qNN.jsonl`           每题原始 stream-json 事件流（用于校准/复核）
- `<run_dir>/qNN.stderr.txt`      每题 stderr
- `<run_dir>/qNN.trace.json`      每题归一化后的完整 trace（工具/思考/用量/产物/轨迹）
- `<run_dir>/manifest.json`       整批运行清单（题数、每题状态、事件与轨迹路径）
- `<artifact_dir>/qNN/`           每题文件产物

测试集来源（优先级从高到低）
------------------------------------------------
1. `--questions <json>`      外部 JSON 字符串数组
2. `--questions-xlsx <xlsx>` 外部 xlsx，取表头为 query 的列
3. 脚本同目录下的 `testset.xlsx`（自动查找；历史名 `测试集.xlsx` 仍兼容）
4. 内置 12 题

用法
------------------------------------------------
    # 1) 驱动本地 WorkBuddy CLI 跑 12 题（需已登录）
    python workbuddy_trace_eval.py --preflight

    # 2) 自动发题 + 收全量 trace（需 CLI 有凭证，见上）
    python workbuddy_trace_eval.py --auth-token <token>
    python workbuddy_trace_eval.py --questions my_questions.json --out wb_demo/trace.xlsx
    python workbuddy_trace_eval.py --resume          # 断点续跑，跳过已完成的题
    python workbuddy_trace_eval.py --dry-run         # 只列题、不执行

    # 3) 离线：自动发现最近会话轨迹，汇成同一份 Excel（--transcripts auto）
    python workbuddy_trace_eval.py --backend transcript --transcripts auto

    # 3b) 或指定具体轨迹目录 / 文件（每题一个，按位置对应题号）
    python workbuddy_trace_eval.py --backend transcript ^
        --transcripts "%USERPROFILE%\\.workbuddy\\projects\\c-Users-x-WorkBuddy-2026-10-21-16-52-51"

    # 4) 借 WorkBuddy 本地网关跑题（需自备网关密码）
    python workbuddy_trace_eval.py --backend gateway --gateway-password <pwd>

    transcript 后端以**会话自身记录为准**：「问题」列取会话里用户真实发出的
    `<user_query>`（取不到退回 ai-title，再退回测试集题面），「轮次」取会话里
    真实的多轮提问数；测试集题面只在按位置配对会话文件时起索引作用。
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
from datetime import datetime

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

# ---------------------------------------------------------------------------
# 测试集（12 题）——与其它 runner 脚本逐字相同的题面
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

#: 判定「实质回答」的字符下限。低于此值视为没有作答。
MIN_SUBSTANTIVE_CHARS = 200

#: 计划模式提示词（与 codex 版同构）。WorkBuddy 有真·Plan 模式（EnterPlanMode/
#: ExitPlanMode 工具 + `--permission-mode plan`），但无头单轮里最稳的做法仍是
#: 在题面里要求先出计划，行为上贴近 plan 模式；如实记进「Plan来源」。
PLAN_MODE_PREFIX = (
    "【计划模式】请先输出一份完整的执行计划（分步骤、每步说明用什么工具取什么数），"
    "然后**立即按计划逐步执行并给出最终结果**，不要停下来等我确认。"
    "计划要写全，不要省略。\n\n"
)


def load_questions_from_excel(path: str) -> list[str]:
    """从 xlsx 读取测试集：取表头为 query 的那一列；无表头则取第一列。"""
    import openpyxl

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
        ci, data = 0, rows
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
# WorkBuddy 安装 / 运行环境定位
# ---------------------------------------------------------------------------
def workbuddy_home() -> str:
    """WorkBuddy 的用户数据目录（默认 `~/.workbuddy`）。"""
    env = (os.environ.get("WORKBUDDY_HOME")
           or os.environ.get("WORKBUDDY_CONFIG_DIR")
           or os.environ.get("CODEBUDDY_HOME"))
    if env:
        return env
    return os.path.join(os.path.expanduser("~"), ".workbuddy")


def codebuddy_home() -> str:
    """codebuddy CLI 自己的用户数据目录（默认 `~/.codebuddy`）。

    独立于 WorkBuddy 桌面端：终端直接拉起的 CLI 把会话轨迹写在这里，而不是
    `~/.workbuddy/projects`。所以要两处都找，才能保证 trace 收全。
    """
    env = os.environ.get("CODEBUDDY_CONFIG_DIR") or os.environ.get("CODEBUDDY_HOME")
    if env:
        return env
    return os.path.join(os.path.expanduser("~"), ".codebuddy")


def transcript_roots() -> list[str]:
    """所有可能落会话轨迹的 `<home>/projects` 目录（GUI 与 CLI 各一份）。"""
    roots: list[str] = []
    for home in (workbuddy_home(), codebuddy_home()):
        p = os.path.join(home, "projects")
        if p not in roots:
            roots.append(p)
    return roots


def discover_transcripts(since: float | None = None,
                         cwd: str | None = None) -> list[str]:
    """自动发现本机会话轨迹（按修改时间升序）。

    - `since`：只收修改时间不早于该 Unix 时间戳的文件；默认最近 24 小时。
    - `cwd`：只挑该工作目录对应的 project slug（不给则不过滤）。
    """
    if since is None:
        since = time.time() - 24 * 3600
    slug = project_slug(cwd) if cwd else None
    hits: list[str] = []
    for root in transcript_roots():
        if not os.path.isdir(root):
            continue
        for d in glob.glob(os.path.join(root, "*")):
            if not os.path.isdir(d):
                continue
            if slug and os.path.basename(d) != slug:
                continue
            for f in glob.glob(os.path.join(d, "*.jsonl")):
                if os.path.basename(f).startswith("agent-"):
                    continue
                try:
                    if os.path.getmtime(f) < since:
                        continue
                except OSError:
                    continue
                hits.append(f)
    return sorted(set(hits), key=lambda p: os.path.getmtime(p))


def _existing_drives() -> list[str]:
    if os.name != "nt":
        return []
    out: list[str] = []
    for letter in "CDEFGHIJK":
        if os.path.exists(letter + ":\\"):
            out.append(letter + ":")
    return out


def _install_from_processes() -> list[str]:
    """从正在跑的 WorkBuddy 进程的命令行里抠出安装目录。"""
    if os.name != "nt":
        return []
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-CimInstance Win32_Process -Filter \"Name='WorkBuddy.exe'\" | "
             "Select-Object -ExpandProperty ExecutablePath -Unique)"],
            capture_output=True, text=True, timeout=25,
            encoding="utf-8", errors="replace",
        ).stdout or ""
    except Exception:
        return []
    hits: list[str] = []
    for line in out.splitlines():
        p = line.strip().strip('"')
        if p.lower().endswith("workbuddy.exe"):
            hits.append(os.path.dirname(p))
    return hits


def find_workbuddy_install() -> str | None:
    """定位 WorkBuddy 安装目录（含 `resources/app.asar.unpacked/cli`）。"""
    env = os.environ.get("WORKBUDDY_INSTALL") or os.environ.get("WORKBUDDY_ROOT")
    cands: list[str] = []
    if env:
        cands.append(env)
    cands += _install_from_processes()
    for root in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                 os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                 os.environ.get("LOCALAPPDATA", ""),
                 os.path.expanduser("~")):
        if root:
            for name in ("WorkBuddy", "Work Buddy"):
                cands.append(os.path.join(root, name))
    for drive in _existing_drives():
        cands += [os.path.join(drive + os.sep, "Program Flies", "WorkBuddy"),
                  os.path.join(drive + os.sep, "Program Files", "WorkBuddy"),
                  os.path.join(drive + os.sep, "WorkBuddy")]
    cands.append(os.path.join(workbuddy_home(), "app"))
    seen: set[str] = set()
    for c in cands:
        if not c or c in seen:
            continue
        seen.add(c)
        if os.path.isdir(os.path.join(c, "resources", "app.asar.unpacked", "cli")):
            return c
    return None


def find_bundled_node(install: str | None) -> str | None:
    """WorkBuddy 自带 node（`<home>/binaries/node/versions/*/node.exe`）。"""
    env = os.environ.get("WORKBUDDY_NODE")
    if env and os.path.exists(env):
        return env
    for pat in (os.path.join(workbuddy_home(), "binaries", "node", "versions", "*", "node.exe"),
                os.path.join(workbuddy_home(), "binaries", "node", "*", "node.exe")):
        hits = sorted(glob.glob(pat))
        if hits:
            return hits[-1]
    return shutil.which("node")


def find_codebuddy_cli(install: str | None) -> str:
    """定位 WorkBuddy 内置的 codebuddy CLI 入口（`bin/codebuddy`）。"""
    env = os.environ.get("WORKBUDDY_CLI") or os.environ.get("CODEBUDDY_CLI")
    if env and os.path.exists(env):
        return env
    if install:
        c = os.path.join(install, "resources", "app.asar.unpacked", "cli", "bin", "codebuddy")
        if os.path.exists(c):
            return c
    hits = glob.glob(os.path.join(workbuddy_home(), "**", "cli", "bin", "codebuddy"),
                     recursive=True)
    if hits:
        return hits[0]
    p = shutil.which("codebuddy") or shutil.which("cbc")
    if p:
        return p
    sys.exit("找不到 WorkBuddy 的 codebuddy CLI；请用环境变量 WORKBUDDY_CLI 指定 "
             "绝对路径（.../resources/app.asar.unpacked/cli/bin/codebuddy）。")


#: CLI 自己认的模型凭证 / 端点环境变量（命令行给的值优先于已有 env）。
CRED_ENV = {
    "auth_token": "CODEBUDDY_AUTH_TOKEN",
    "api_key": "CODEBUDDY_API_KEY",
    "base_url": "CODEBUDDY_BASE_URL",
}


def credential_env(creds: dict | None) -> dict:
    """把 `--auth-token / --api-key / --base-url` 映射成 CLI 认的环境变量。"""
    out: dict[str, str] = {}
    for src, key in CRED_ENV.items():
        val = (creds or {}).get(src) or os.environ.get(key, "")
        if val:
            out[key] = val
    return out


def build_cli_env(base_env: dict, install: str | None,
                  creds: dict | None = None) -> dict:
    """复刻 WorkBuddy 主进程 spawn CLI 时的关键环境，并挂上模型凭证。"""
    env = dict(base_env)
    # WorkBuddy 打包版只带 lite-wb bundle，bin/codebuddy 必须靠这个开关命中它；
    # 否则它会去 require 并不存在的 ../dist/codebuddy(-headless)。
    env.setdefault("CODEBUDDY_FORCE_LITE_WB_BUNDLE", "1")
    env.setdefault("WORKBUDDY_HOME", workbuddy_home())
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("TERM_PROGRAM", None)
    for key, val in credential_env(creds).items():
        if val:
            env[key] = val
    return env


def _launcher(cli: str, node: str | None, install: str | None) -> tuple[list[str], dict]:
    """返回 (命令前缀, 额外 env)。

    两种等价起法：① 内置 node 直接跑 `bin/codebuddy`（推荐，独立于 GUI）；
    ② 用 `WorkBuddy.exe` 当 node（需 ELECTRON_RUN_AS_NODE=1），仅在找不到内置 node 时兜底。
    """
    if cli.endswith((".js", ".mjs", ".cjs")):
        n = node or find_bundled_node(install)
        if n:
            return [n, cli], {}
    n = node or find_bundled_node(install)
    if n:
        return [n, cli], {}
    if os.name == "nt" and install:
        exe = os.path.join(install, "WorkBuddy.exe")
        if os.path.exists(exe):
            return [exe, cli], {"ELECTRON_RUN_AS_NODE": "1"}
    sys.exit("找不到 node，无法启动 WorkBuddy CLI；请用 --node 或 WORKBUDDY_NODE 指定。")


# ---------------------------------------------------------------------------
# 进程工具
# ---------------------------------------------------------------------------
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
# 非交互模式下的「卡在确认」自救（与其它 runner 同一套判据）
# ---------------------------------------------------------------------------
CLARIFY_MARKERS = (
    "请选择", "请选一", "选一", "请确认", "请回复", "请告知", "请指示", "请问",
    "请从以下", "从以下方式中", "需要你确认", "需要你先确认", "是否允许",
    "是否需要我", "需要我继续", "你想怎么", "先确认一下", "确认执行方式",
    "请提供", "选好后", "你选一个", "回复序号", "回复对应编号", "回复编号",
    "确认后我",
)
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

#: 仅「模型凭证缺失」的特征串（实测原话）。刻意不用泛化的 "authentication required"：
#: 工具级鉴权失败（如 WebSearch 未授权）也带这句，但模型本身是通的，不该判成未登录、
#: 更不该据此中止整批。
AUTH_MARKERS = ("please use /login", "sign in to your account", "未登录", "请先登录")


def needs_clarification(text: str) -> bool:
    """最终输出是否停在「等你确认」上（按句判，放过交付后的可选邀请）。"""
    if not text:
        return False
    for sent in re.split(r"[。；;！!？?\n]", text[-3000:]):
        s = sent.strip()
        if not s:
            continue
        if not (any(m in s for m in CLARIFY_MARKERS) or CLARIFY_RE.search(s)):
            continue
        if any(h in s for h in CONDITIONAL_HINTS) and len(text) >= MIN_SUBSTANTIVE_CHARS:
            continue
        return True
    return False


def looks_unauthenticated(text: str) -> bool:
    t = (text or "").lower()
    return any(m in t for m in AUTH_MARKERS)


# ---------------------------------------------------------------------------
# 运行单题（CLI 后端）
# ---------------------------------------------------------------------------
#: 事件文件轮询间隔（秒）。CLI 的 stream-json 逐行落盘，活性按**文件增长**判。
_STALL_POLL_SECONDS = 2.0
#: 启动阶段（还没出过任何事件）的兜底静默上限（秒）：两道活性闸都没配时用它。
STARTUP_STALL_SECONDS = 600


def _exec_cli(prefix: list[str], args: list[str], workdir: str, env: dict,
              timeout: int, events_path: str, stderr_path: str, append: bool,
              idle_stall: float = 0.0, inflight_stall: float = 0.0) -> dict:
    """执行一次 WorkBuddy CLI；事件流写到 events_path（append=True 时追加）。

    ``timeout``（秒）是本轮墙钟上限，**0 = 不限**（跑批侧的现行口径，见
    ``[trace] timeout_seconds``）。不加墙钟时由两道活性闸兜底，语义与另几家 runner
    同名同义（``--idle-stall`` / ``--inflight-stall``）：

    - ``inflight_stall``：**已经出过事件**之后又静默这么久 = 某一步没走完；
    - 启动阶段（还没有任何事件）用 ``max(idle_stall, inflight_stall)``，
      两者都没配时用 ``STARTUP_STALL_SECONDS``——冷启动要起 node、连 MCP，
      不能按在途闸切。

    闸到就杀进程树并把 ``stalled`` 带回，状态列写「无进展」，补跑判据才认得出这一格。
    """
    mode = "ab" if append else "wb"
    returncode = None
    timed_out = False
    stalled = False
    spawn_error = None
    t0 = time.time()
    try:
        with open(events_path, mode) as fo, open(stderr_path, mode) as fe:
            proc = subprocess.Popen(
                prefix + args,
                stdin=subprocess.DEVNULL,
                stdout=fo, stderr=fe,
                cwd=workdir, env=env,
            )
            try:
                last_size = os.path.getsize(events_path)
            except OSError:
                last_size = 0
            seen_event = last_size > 0
            last_growth = t0
            startup_limit = max(idle_stall, inflight_stall) or STARTUP_STALL_SECONDS
            while True:
                try:
                    returncode = proc.wait(timeout=_STALL_POLL_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    pass
                now = time.time()
                try:
                    size = os.path.getsize(events_path)
                except OSError:
                    size = last_size
                if size > last_size:
                    last_size = size
                    last_growth = now
                    seen_event = True
                if timeout and now - t0 > timeout:
                    timed_out = True
                limit = (inflight_stall or idle_stall) if seen_event else startup_limit
                if not timed_out and limit and now - last_growth > limit:
                    stalled = True
                if timed_out or stalled:
                    kill_tree(proc.pid)
                    try:
                        returncode = proc.wait(timeout=30)
                    except Exception:
                        pass
                    break
    except Exception as exc:
        spawn_error = f"{type(exc).__name__}: {exc}"
    return {"returncode": returncode, "timed_out": timed_out,
            "stalled": stalled,
            "spawn_error": spawn_error, "elapsed": time.time() - t0}


def run_query(prefix: list[str], base_env: dict, idx: int, question: str, *,
              timeout: int, run_dir: str, permission_mode: str, model: str,
              additive_dirs: list[str], max_followups: int, reply: str | None,
              plan_mode: bool, resume_extra: list[str], mcp_config: str = "",
              idle_stall: float = 0.0, inflight_stall: float = 0.0) -> dict:
    """跑一道题，返回原始记录（含时间、退出码、事件文件路径）。

    首轮 `-p` 起新会话；若最终输出是澄清提问，则用 `--resume <session_id>` 在同一
    会话内追加答复（同一套 `--output-format stream-json`），最多 max_followups 轮。
    """
    qid = f"q{idx:02d}"
    workdir = os.path.join(run_dir, qid)
    os.makedirs(workdir, exist_ok=True)

    events_path = os.path.join(run_dir, f"{qid}.jsonl")
    stderr_path = os.path.join(run_dir, f"{qid}.stderr.txt")
    prompt = (PLAN_MODE_PREFIX + question) if plan_mode else question

    base_flags = ["--output-format", "stream-json", "--permission-mode", permission_mode]
    if mcp_config:
        base_flags += ["--mcp-config", mcp_config]
    if model:
        base_flags += ["--model", model]
    for d in additive_dirs:
        base_flags += ["--add-dir", d]
    base_flags += resume_extra

    print(f"\n{'=' * 78}\n[{qid}] {question.splitlines()[0][:60]}...")
    print(f"[{qid}] workdir={workdir}  permission-mode={permission_mode}")

    started = datetime.now().astimezone()
    t0 = time.time()
    returncode = None
    timed_out = False
    stalled = False
    spawn_error = None
    session_id = None
    rounds = 0

    for k in range(max_followups + 1):
        if k == 0:
            args = ["-p", prompt] + base_flags
        else:
            if not session_id:
                break
            print(f"[{qid}] 检测到最终输出是澄清提问 → 同一会话内自动续答（第 {k} 轮）")
            args = ["-p", reply or DEFAULT_REPLY, "--resume", session_id] + base_flags

        r = _exec_cli(prefix, args, workdir, base_env, timeout,
                      events_path, stderr_path, append=(k > 0),
                      idle_stall=idle_stall, inflight_stall=inflight_stall)
        rounds += 1
        returncode = r["returncode"]
        timed_out = r["timed_out"]
        stalled = r["stalled"]
        spawn_error = r["spawn_error"]

        events, _ = read_jsonl(events_path)
        info = classify_stream(events)
        session_id = info["thread_id"] or session_id

        if timed_out or stalled or spawn_error or returncode != 0:
            break
        if k >= max_followups:
            break
        if not needs_clarification(info["final_output"]):
            break

    elapsed = time.time() - t0
    ended = datetime.now().astimezone()
    print(f"[{qid}] 退出码={returncode} 耗时={elapsed:.1f}s 轮次={rounds}"
          + ("  (超时终止)" if timed_out else "")
          + ("  (无进展，已按活性闸收工)" if stalled else ""))

    return {
        "qid": qid, "idx": idx, "question": question, "workdir": workdir,
        "events_path": events_path, "stderr_path": stderr_path,
        "started": started, "ended": ended, "elapsed": elapsed,
        "returncode": returncode, "timed_out": timed_out, "stalled": stalled,
        "spawn_error": spawn_error,
        "t0": t0, "thread_id": session_id, "rounds": rounds, "plan_mode": plan_mode,
    }


# ---------------------------------------------------------------------------
# 事件/transcript 解析
# ---------------------------------------------------------------------------
def read_jsonl(path: str) -> tuple[list[dict], list[str]]:
    events: list[dict] = []
    bad: list[str] = []
    if not path or not os.path.exists(path):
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


def _jsonify(v) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    try:
        return json.dumps(v, ensure_ascii=False, indent=1)
    except Exception:
        return str(v)


def _flatten_content(v) -> str:
    """把 content（str / block 列表）拍平成纯文本。"""
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        return "\n".join(p for p in (_flatten_content(x) for x in v) if p)
    if isinstance(v, dict):
        t = v.get("type")
        if t == "tool_result":
            return _flatten_content(v.get("content"))
        for key in ("text", "content", "thinking", "output"):
            if key in v:
                return _flatten_content(v[key])
        return _jsonify(v)
    return str(v)


def _content_blocks(msg: dict) -> list:
    c = msg.get("content")
    if isinstance(c, list):
        return c
    if isinstance(c, str):
        return [{"type": "text", "text": c}]
    return []


PLAN_TOOL_RE = re.compile(r"(TaskCreate|TaskUpdate|TodoWrite|update_plan|^plan)", re.I)


def _maybe_todo(tc: dict, todo_items: list[dict]) -> None:
    """把计划类工具调用抽成 plan item（WorkBuddy 用 TaskCreate/TaskUpdate）。"""
    if not PLAN_TOOL_RE.search(tc["name"]):
        return
    try:
        args = (json.loads(tc["args"])
                if isinstance(tc["args"], str) and tc["args"].strip().startswith("{") else {})
    except Exception:
        args = {}
    if isinstance(args, dict):
        content = (args.get("subject") or args.get("description") or args.get("content")
                   or args.get("activeForm") or "")
        if content:
            todo_items.append({"content": str(content), "status": str(args.get("status") or "")})


def classify_stream(events: list[dict]) -> dict:
    """把 `--output-format stream-json` 事件流拆成结构化 trace。

    事件形态（CodeBuddy/Claude-Code 系）：
      system  : {type:system, subtype:init|status, session_id, tools, mcp_servers, model}
      assistant: {type:assistant, message:{model, content:[text|tool_use|thinking], usage}}
      user    : {type:user, message:{content:[tool_result{...}]}}
      result  : {type:result, subtype:success|error_during_execution, result, usage,
                 session_id, num_turns, duration_ms, is_error, permission_denials}
    """
    session_id = None
    model = ""
    tools: list[str] = []
    mcp_servers: list[dict] = []
    errors: list[str] = []
    reasoning: list[dict] = []
    todo_items: list[dict] = []
    final_output = ""
    item_types: list[str] = []
    pending: dict[str, dict] = {}
    order: list[str] = []
    usages: list[dict] = []
    result_usage: dict | None = None
    result_text = ""
    num_turns = None
    subtype = ""
    is_error = False
    permission_denials: list[str] = []

    for ev in events:
        etype = ev.get("type")
        item_types.append(str(etype))
        sid = ev.get("session_id")
        if sid:
            session_id = sid

        if etype == "system":
            if ev.get("subtype") == "init":
                tools = ev.get("tools") or tools
                mcp_servers = ev.get("mcp_servers") or mcp_servers
                model = ev.get("model") or model
            continue

        if etype == "assistant":
            msg = ev.get("message") or {}
            if not isinstance(msg, dict):
                continue
            model = msg.get("model") or model
            u = msg.get("usage")
            if isinstance(u, dict) and u:
                usages.append(u)
            for b in _content_blocks(msg):
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt in ("tool_use", "function_call"):
                    tid = b.get("id") or b.get("tool_use_id") or f"anon{len(order)}"
                    tc = {
                        "name": str(b.get("name") or bt),
                        "args": _jsonify(b.get("input") if b.get("input") is not None
                                         else b.get("arguments")),
                        "result": "", "error": "", "status": "", "item_type": bt,
                    }
                    if tid not in pending:
                        order.append(tid)
                    pending[tid] = tc
                    _maybe_todo(tc, todo_items)
                elif bt in ("thinking", "redacted_thinking"):
                    txt = b.get("thinking") or b.get("text") or ""
                    if isinstance(txt, str) and txt.strip():
                        reasoning.append({"step": "", "text": txt})
                elif bt == "text":
                    txt = b.get("text") or ""
                    if isinstance(txt, str) and txt.strip():
                        final_output = txt  # 取最后一条
            continue

        if etype == "user":
            msg = ev.get("message") or {}
            for b in _content_blocks(msg if isinstance(msg, dict) else {}):
                if not isinstance(b, dict) or b.get("type") != "tool_result":
                    continue
                tid = b.get("tool_use_id")
                tc = pending.get(tid) if tid else None
                if tc is None:
                    tc = {"name": str(b.get("name") or "tool_result"), "args": "",
                          "result": "", "error": "", "status": "", "item_type": "tool_result"}
                    if tid:
                        order.append(tid)
                        pending[tid] = tc
                tc["result"] = _flatten_content(b.get("content"))
                if b.get("is_error"):
                    tc["status"] = "failed"
                    tc["error"] = tc["result"] or "tool_result is_error"
                else:
                    tc["status"] = "completed"
            continue

        if etype == "result":
            subtype = str(ev.get("subtype") or "")
            is_error = bool(ev.get("is_error"))
            u = ev.get("usage")
            if isinstance(u, dict) and u:
                result_usage = u
            if isinstance(ev.get("result"), str):
                result_text = ev["result"]
            num_turns = ev.get("num_turns")
            for d in ev.get("permission_denials") or []:
                permission_denials.append(
                    str(d.get("tool_name") or d.get("name") or d) if isinstance(d, dict) else str(d))
            #: result 事件自带 `errors` 数组（如未登录原话就在里面），优先取它；
            #: 取不到再退回 result/subtype，避免真实错误被丢掉。
            for e in ev.get("errors") or []:
                if e:
                    errors.append(str(e))
            if is_error and not (ev.get("errors") or []):
                errors.append(result_text or subtype or "result is_error")
            continue

        if etype == "error":
            msg = ev.get("message") or _jsonify(ev.get("error"))
            if msg:
                errors.append(str(msg))
            continue

    tool_calls = [pending[t] for t in order if t in pending]

    usage = {"input_tokens": 0, "cached_input_tokens": 0,
             "cache_write_input_tokens": 0, "output_tokens": 0,
             "reasoning_output_tokens": 0}
    src = usages if any(usages) else ([result_usage] if result_usage else [])
    for u in src:
        usage["input_tokens"] += int(u.get("input_tokens") or 0)
        usage["output_tokens"] += int(u.get("output_tokens") or 0)
        usage["cached_input_tokens"] += int(u.get("cache_read_input_tokens") or 0)
        usage["cache_write_input_tokens"] += int(u.get("cache_creation_input_tokens") or 0)
        usage["reasoning_output_tokens"] += int(u.get("reasoning_tokens") or 0)
    usage["total_tokens"] = (usage["input_tokens"] + usage["output_tokens"]
                             + usage["cached_input_tokens"]
                             + usage["cache_write_input_tokens"])

    if not final_output and result_text:
        final_output = result_text

    return {
        "thread_id": session_id, "usage": usage, "tool_calls": tool_calls,
        "final_output": final_output, "errors": errors, "reasoning": reasoning,
        "todo_items": todo_items, "model": model, "tools": tools,
        "mcp_servers": mcp_servers, "item_types": item_types,
        "num_turns": num_turns, "subtype": subtype, "is_error": is_error,
        "permission_denials": permission_denials,
    }


# ---- 本地会话 transcript（WorkBuddy 自己写在 ~/.workbuddy/projects 下的轨迹） ----

def project_slug(cwd: str) -> str:
    """`c:\\Users\\x\\WorkBuddy\\ts` -> `c-Users-x-WorkBuddy-ts`。"""
    return re.sub(r"[\\/:]", "-", os.path.abspath(cwd))


def find_transcript(session_id: str, cwd: str) -> str | None:
    """按 session_id（+ cwd 线索）定位本机会话 transcript。"""
    if not session_id:
        return None
    for base in transcript_roots():
        if not os.path.isdir(base):
            continue
        direct = os.path.join(base, project_slug(cwd), f"{session_id}.jsonl")
        if os.path.exists(direct):
            return direct
    for base in transcript_roots():
        if not os.path.isdir(base):
            continue
        for pat in (os.path.join(base, "*", f"{session_id}*.jsonl"),
                    os.path.join(base, "**", f"{session_id}*.jsonl")):
            hits = sorted(glob.glob(pat, recursive=True))
            if hits:
                return hits[0]
    return None


def _tx_blocks(ev: dict) -> list:
    blocks = ev.get("content")
    if isinstance(blocks, str):
        try:
            blocks = json.loads(blocks)
        except Exception:
            blocks = None
    if isinstance(blocks, list):
        return blocks
    if isinstance(blocks, dict):
        return [blocks]
    return []


def _tx_reasoning_text(ev: dict) -> str:
    """思考文本藏在 rawContent.text（type=reasoning_text）。"""
    rc = ev.get("rawContent")
    if isinstance(rc, dict) and rc.get("text"):
        return str(rc["text"])
    for b in _tx_blocks(ev):
        if isinstance(b, dict) and (b.get("thinking") or b.get("text")):
            return str(b.get("thinking") or b.get("text"))
    return ""


_USER_QUERY_RE = re.compile(r"<user_query>\s*(.*?)\s*</user_query>", re.S)
_REMINDER_RE = re.compile(r"<system-reminder\b[^>]*>.*?</system-reminder>", re.S)


def _tx_user_query(ev: dict) -> str:
    """从用户消息里取真实提问：优先 <user_query> 标签，其次剥掉 <system-reminder> 注入块。

    WorkBuddy 会把身份文件（SOUL/IDENTITY/USER）、时间、记忆与技能提醒等作为
    `<system-reminder>` 注入到同一条 user 消息里，真正的提问在末尾的
    `<user_query>` 中。若两个标记都取不到，说明这条消息整体是注入上下文，返回空串。
    """
    parts = [str(b.get("text") or b.get("content") or "")
             for b in _tx_blocks(ev) if isinstance(b, dict)]
    txt = "\n".join(parts).strip()
    if not txt:
        raw = ev.get("content")
        txt = raw.strip() if isinstance(raw, str) else ""
    if not txt:
        return ""
    hits = [m.strip() for m in _USER_QUERY_RE.findall(txt) if m.strip()]
    if hits:
        return "\n".join(hits)
    rest = _REMINDER_RE.sub("", txt).strip()
    if not rest or rest.startswith("<") or len(rest) > 4000:
        return ""
    return rest


def parse_transcript(path: str) -> dict:
    """解析 WorkBuddy 会话 transcript（本地权威逐条记录）。

    记录类型：session-meta / message(user|assistant) / reasoning / function_call /
    function_call_result / file-history-snapshot / ai-title。

    用量：每个模型请求（step）恰好一条记录带 `providerData.usage`
    （{inputTokens, outputTokens, inputTokensDetails[].cached_tokens,
      outputTokensDetails[].reasoning_tokens}），按请求累加即可。
    口径与另三个脚本对齐：输入 = inputTokens - cached（非缓存 prompt），
    缓存读 = cached。
    """
    events, bad = read_jsonl(path)
    session_id = None
    model = ""
    by_call: dict[str, dict] = {}
    order: list[str] = []
    final_output = ""
    errors: list[str] = []
    user_prompts: list[str] = []
    title = ""
    usage = {"input_tokens": 0, "cached_input_tokens": 0,
             "cache_write_input_tokens": 0, "output_tokens": 0,
             "reasoning_output_tokens": 0}
    #: messageId -> (优先级, 思考文本)。专用 reasoning 记录优先于 function_call
    #: 里的 providerData.reasoning，避免同一步被记两次。
    reason_by_msg: dict[str, tuple[int, str]] = {}
    reason_order: list[str] = []

    def put_reasoning(mid, txt, prio: int) -> None:
        if not txt or not isinstance(txt, str) or not txt.strip():
            return
        key = mid or f"anon{len(reason_order)}"
        prev = reason_by_msg.get(key)
        if prev is None:
            reason_by_msg[key] = (prio, txt)
            reason_order.append(key)
        elif prio > prev[0]:
            reason_by_msg[key] = (prio, txt)

    for ev in events:
        t = ev.get("type")
        pd = ev.get("providerData") or {}
        if pd.get("model"):
            model = pd["model"]
        if ev.get("sessionId"):
            session_id = ev["sessionId"]

        u = pd.get("usage")
        if isinstance(u, dict) and u:
            det_in = u.get("inputTokensDetails") or [{}]
            det_out = u.get("outputTokensDetails") or [{}]
            cached = int((det_in[0] or {}).get("cached_tokens") or 0) if det_in else 0
            reas = int((det_out[0] or {}).get("reasoning_tokens") or 0) if det_out else 0
            tin = int(u.get("inputTokens") or u.get("input_tokens") or 0)
            usage["input_tokens"] += max(0, tin - cached)
            usage["cached_input_tokens"] += cached
            usage["output_tokens"] += int(u.get("outputTokens") or u.get("output_tokens") or 0)
            usage["reasoning_output_tokens"] += reas

        if t == "message":
            if ev.get("role") == "user":
                uq = _tx_user_query(ev)
                if uq:
                    user_prompts.append(uq)
                continue
            if ev.get("role") == "assistant":
                txt = "\n".join(b.get("text") or "" for b in _tx_blocks(ev)
                                if isinstance(b, dict)
                                and b.get("type") in ("text", "output_text")).strip()
                if txt:
                    final_output = txt
            continue

        if t == "ai-title":
            if ev.get("aiTitle"):
                title = str(ev["aiTitle"])
            continue

        if t == "reasoning":
            put_reasoning(pd.get("messageId") or ev.get("id"),
                          _tx_reasoning_text(ev) or pd.get("reasoning"), prio=2)
            continue

        if t == "function_call":
            tid = ev.get("callId") or ev.get("id") or f"anon{len(order)}"
            tc = {
                "name": str(ev.get("name") or ""),
                "args": (ev.get("arguments") if isinstance(ev.get("arguments"), str)
                         else _jsonify(ev.get("arguments"))),
                "result": "", "error": "", "status": "", "item_type": "function_call",
            }
            put_reasoning(pd.get("messageId") or tid, pd.get("reasoning"), prio=1)
            by_call[tid] = tc
            order.append(tid)
            continue

        if t == "function_call_result":
            tid = ev.get("callId")
            tc = by_call.get(tid) if tid else None
            if tc is None:
                tc = {"name": str(ev.get("name") or "tool_result"), "args": "",
                      "result": "", "error": "", "status": "",
                      "item_type": "function_call_result"}
                if tid:
                    order.append(tid)
                    by_call[tid] = tc
            tc["result"] = _flatten_content(ev.get("output"))
            status = str(ev.get("status") or "")
            tc["status"] = status or ("completed" if tc["result"] else "")
            if ev.get("isError") or ev.get("is_error") or "error" in status.lower():
                tc["error"] = tc["result"] or status
            continue

    usage["total_tokens"] = (usage["input_tokens"] + usage["output_tokens"]
                             + usage["cached_input_tokens"]
                             + usage["cache_write_input_tokens"])
    reasoning = [{"step": "", "text": reason_by_msg[m][1]} for m in reason_order]

    return {
        "thread_id": session_id, "model": model, "reasoning": reasoning,
        "tool_calls": [by_call[t] for t in order if t in by_call],
        "final_output": final_output, "errors": errors, "usage": usage, "bad_lines": bad,
        "user_prompts": user_prompts, "title": title,
    }

def collect_subagent_transcripts(project_dir: str, t0: float) -> list[dict]:
    """同一 project 目录下、本次运行期间新写的 `agent-*.jsonl` = 子 Agent 会话。"""
    out: list[dict] = []
    if not os.path.isdir(project_dir):
        return out
    for p in sorted(glob.glob(os.path.join(project_dir, "agent-*.jsonl"))):
        try:
            if t0 and os.path.getmtime(p) < t0 - 2:
                continue
        except OSError:
            continue
        info = parse_transcript(p)
        out.append({
            "key": os.path.basename(p),
            "label": os.path.basename(p).replace("agent-", "").replace(".jsonl", ""),
            "tool_calls": info["tool_calls"], "skills": [],
            "reasoning": info["reasoning"],
            "reasoning_chars": sum(len(b["text"]) for b in info["reasoning"]),
            "usage": info["usage"], "status": "unknown", "seconds": 0,
        })
    return out


# ---------------------------------------------------------------------------
# Skill / 子 Agent / Plan 提取
# ---------------------------------------------------------------------------
SKILL_PATH_RE = re.compile(r"[\\/]skills[\\/]([^\\/\s\"'<>|]+)")
SKILL_FILE_RE = re.compile(r"([^\\/\s\"'<>|]+)[\\/]SKILL\.md", re.I)
SKILL_NAME_RE = re.compile(r"(harness-[A-Za-z0-9][A-Za-z0-9_\-]{1,60})")
#: WorkBuddy 里真正「派生」子 Agent 的工具名（`Agent` 是内置 Task/子 Agent 工具）。
AGENT_TOOL_RE = re.compile(
    r"^(Agent|Task|spawn_agent|create_agent|delegate|dispatch_agent|subagent|sub_agent"
    r"|task_agent|run_agent|agent_task|new_agent|sessions_spawn)$", re.I)


#: 明显是通配/扩展名而非技能名的捕获（如 `skills/*.md`、`skills/<name>.md`）。
BAD_SKILL_RE = re.compile(r"[*?\[\]{}<>]")


def _is_skill_name(v: str) -> bool:
    return bool(v) and not BAD_SKILL_RE.search(v) and not v.lower().endswith(".md")


def _scan_skill_paths(blobs: list[str]) -> list[str]:
    found: list[str] = []
    for blob in blobs:
        if not blob:
            continue
        for rgx in (SKILL_PATH_RE, SKILL_FILE_RE):
            for m in rgx.finditer(blob):
                v = m.group(1).strip()
                if _is_skill_name(v) and v not in found:
                    found.append(v)
    return found


def extract_skills(tool_calls: list[dict]) -> list[str]:
    """「调用」只认硬证据：工具名/Skill 字段，或真的读了 `<name>/SKILL.md`。"""
    found: list[str] = []

    def add(v):
        s = str(v).strip().strip("`'\"")
        if _is_skill_name(s) and s not in found:
            found.append(s)

    blobs = []
    for tc in tool_calls:
        blobs.append(f"{tc['args']}\n{tc['result']}")
        if tc["name"].lower() in ("skill", "skill_tool"):
            try:
                a = json.loads(tc["args"]) if tc["args"].strip().startswith("{") else {}
            except Exception:
                a = {}
            if isinstance(a, dict):
                for k in ("skill", "name", "skill_id", "skillId", "command"):
                    if a.get(k):
                        add(a[k])
    for s in _scan_skill_paths(blobs):
        add(s)
    return found


def extract_mentioned_skills(text: str, tool_calls: list[dict]) -> list[str]:
    """正文里出现、但没真读 SKILL.md 的 skill 名，单独一列，避免与「调用」混淆。"""
    invoked = {s.lower() for s in extract_skills(tool_calls)}
    mentioned: list[str] = []
    for m in SKILL_NAME_RE.finditer(text or ""):
        s = m.group(1)
        if s.lower() not in invoked and s not in mentioned:
            mentioned.append(s)
    return mentioned


def extract_subagents(tool_calls: list[dict]) -> tuple[list[str], list[str], int]:
    """只有确证派生了子 Agent 才填。返回 (输入, 输出, 命中派生工具的次数)。"""
    ins: list[str] = []
    outs: list[str] = []
    hits = 0
    for tc in tool_calls:
        if not AGENT_TOOL_RE.match(tc["name"]):
            continue
        hits += 1
        ins.append(tc["args"])
        outs.append(tc["result"])
    return ins, outs, hits


def extract_plan(tool_calls: list[dict], todo_items: list[dict]) -> dict:
    items = list(todo_items)
    return {"items": items, "source": "tool" if items else "none",
            "snapshots": 1 if items else 0}


def plan_summary(plan: dict) -> str:
    items = plan.get("items") or []
    if not items:
        return ""
    return "\n".join(f"- [{it.get('status') or '·'}] {it.get('content', '')}"
                     for it in items[:20])


def build_process_blocks(reasoning: list[dict], plan: dict,
                         approvals: list[str]) -> list[dict]:
    blocks: list[dict] = []
    for i, b in enumerate(reasoning, start=1):
        blocks.append({"kind": "思考", "seq": i, "step": b.get("step") or "",
                       "text": b.get("text") or "", "status": ""})
    for i, it in enumerate(plan.get("items") or [], start=1):
        blocks.append({"kind": "计划快照", "seq": i, "step": "",
                       "text": it.get("content", ""), "status": it.get("status", "")})
    for i, a in enumerate(approvals, start=1):
        blocks.append({"kind": "审批", "seq": i, "step": "", "text": a, "status": ""})
    return blocks


# ---------------------------------------------------------------------------
# 瞬时故障（复用三平台同一份名单）
# ---------------------------------------------------------------------------
MAX_ATTEMPTS = 3
TRANSIENT_MARKERS = (
    "请稍等片刻后再试", "额度校验失败", "请稍后重试", "消息发送失败", "AI服务调用失败",
    "invalid_request", "rate limit", "too many requests", "429", "502", "503", "504",
    "connection refused", "connection reset", "connection aborted", "socket hang up",
    "econnrefused", "econnreset", "etimedout", "网络连接", "网络错误", "服务不可用",
    "启动超时", "启动即退出", "eaddrinuse", "address already in use",
)


def transient_error(rec: dict, info: dict) -> str | None:
    """本题是否需要重跑（只看基础设施瞬时故障，不动真实失败）。"""
    if rec["spawn_error"]:
        return rec["spawn_error"]
    if rec["timed_out"]:
        return None
    if (rec["returncode"] not in (0, None) and not info["tool_calls"]
            and not info["final_output"] and not info["errors"]):
        return f"退出码 {rec['returncode']} 且无任何事件"
    blob = (" ".join(info["errors"]) + " " + (info["final_output"] or "")).lower()
    for m in TRANSIENT_MARKERS:
        if m.lower() in blob:
            return m
    return None


# ---------------------------------------------------------------------------
# 产物收集
# ---------------------------------------------------------------------------
SKIP_DIRS = {"node_modules", ".git", "__pycache__", ".venv", "venv", ".mypy_cache"}


def snapshot(workdir: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for root, dirs, files in os.walk(workdir):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fn in files:
            p = os.path.join(root, fn)
            try:
                out[p] = os.path.getmtime(p)
            except OSError:
                pass
    return out


def collect_artifacts(workdir: str, before: dict[str, float],
                      dest_root: str, qid: str) -> list[str]:
    after = snapshot(workdir)
    changed = [p for p, mt in after.items()
               if p not in before or mt > before.get(p, 0) + 0.001]
    if not changed:
        return []
    dest = os.path.join(dest_root, qid)
    os.makedirs(dest, exist_ok=True)
    copied: list[str] = []
    for src in changed:
        rel = os.path.relpath(src, workdir)
        if rel.startswith(".."):
            continue
        dst = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        try:
            shutil.copy2(src, dst)
            copied.append(os.path.abspath(src))
        except Exception:
            pass
    return sorted(copied)


# ---------------------------------------------------------------------------
# Excel 输出（列与 sheet 与另三个脚本逐列对齐）
# ---------------------------------------------------------------------------
COLUMNS = [
    ("序号", 6), ("问题", 46), ("开始时间", 20), ("结束时间", 20), ("总耗时(秒)", 11),
    ("输入Token", 11), ("输出Token", 11), ("缓存Token(读)", 13), ("缓存Token(写)", 13),
    ("推理Token", 11), ("总Token", 11),
    ("工具调用数", 10), ("调用工具名", 30), ("工具入参", 60), ("工具返回", 60),
    ("调用Skill名", 26), ("提及Skill名", 26), ("子Agent输入", 50), ("子Agent输出", 50),
    ("最终输出", 90), ("产物文件路径", 46), ("状态", 12), ("错误信息", 46),
    ("Thread ID", 38), ("轮次", 8), ("原始事件文件", 40),
    ("思考块数", 10), ("思考字符数", 11), ("思考轨迹", 80),
    ("Plan来源", 16), ("Plan项数", 9), ("Plan快照数", 11), ("Plan摘要", 60),
    ("审批", 40), ("子Agent数", 10),
    ("子AgentToken", 11), ("子Agent工具调用数", 12), ("子AgentSkill", 26),
    ("子Agent耗时(秒)", 13),
    ("模型", 26),
]

PROCESS_SHEET = "思考与计划"
PROCESS_COLUMNS = [("序号", 6), ("问题序号", 9), ("类型", 10), ("序", 6),
                   ("步骤", 12), ("内容", 100), ("状态", 12)]
SUBAGENT_SHEET = "子Agent明细"
SUBAGENT_COLUMNS = [
    ("序号", 6), ("问题序号", 9), ("子AgentID", 44), ("标签", 20), ("耗时(秒)", 10),
    ("输入Token", 11), ("输出Token", 11), ("缓存Token(读)", 13), ("总Token", 11),
    ("工具调用数", 10), ("工具名", 34), ("Skill", 22), ("状态", 12),
    ("思考块数", 10), ("思考字符数", 11), ("思考轨迹", 60),
]
SUBAGENT_TOOL_SHEET = "子Agent工具调用明细"
SUBAGENT_TOOL_COLUMNS = [
    ("序号", 6), ("问题序号", 9), ("子AgentID", 44), ("子Agent标签", 20), ("调用序", 8),
    ("工具名", 34), ("工具入参", 70), ("工具返回", 70), ("错误", 40), ("状态", 12),
]
PROCESS_KIND_REASONING = "思考"
PROCESS_KIND_PLAN = "计划快照"
PROCESS_KIND_APPROVAL = "审批"

HEADER_FILL = PatternFill("solid", fgColor="1F4E79")
HEADER_FONT = Font(color="FFFFFF", bold=True, size=11)
WRAP_TOP = Alignment(wrap_text=True, vertical="top")
THIN = Side(style="thin", color="BFBFBF")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
_ILLEGAL_IN_CELL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def clip(s: str) -> str:
    s = s if isinstance(s, str) else str(s)
    s = _ILLEGAL_IN_CELL.sub("", s)
    s = s.encode("utf-8", "replace").decode("utf-8")
    return s if len(s) <= CELL_LIMIT else s[:CELL_LIMIT] + "\n…[已截断]"


def numbered(items: list[str]) -> str:
    items = [i for i in items if i and str(i).strip()]
    if not items:
        return ""
    if len(items) == 1:
        return str(items[0])
    return "\n".join(f"【{i + 1}】{v}" for i, v in enumerate(items))


def _write_sheet(ws, columns, rows_vals) -> None:
    for c, (title, width) in enumerate(columns, start=1):
        cell = ws.cell(row=1, column=c, value=title)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER
        ws.column_dimensions[get_column_letter(c)].width = width
    for r, vals in enumerate(rows_vals, start=2):
        for c, v in enumerate(vals, start=1):
            cell = ws.cell(row=r, column=c, value=clip(str(v)))
            cell.alignment = WRAP_TOP
            cell.border = BORDER


def write_excel(rows: list[dict], path: str) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "汇总"
    _write_sheet(ws, COLUMNS, [[row.get(t, "") for t, _ in COLUMNS] for row in rows])
    ws.freeze_panes = "C2"
    for r in range(2, len(rows) + 2):
        ws.row_dimensions[r].height = 150

    detail_cols = [("序号", 6), ("问题序号", 9), ("调用序", 8), ("工具名", 34),
                   ("工具入参", 70), ("工具返回", 70), ("错误", 40), ("状态", 12)]
    vals2 = []
    for row in rows:
        for i, tc in enumerate(row.get("_tool_calls", []), start=1):
            vals2.append([row["序号"], row["序号"], i, tc["name"], tc["args"],
                          tc["result"], tc["error"], tc["status"]])
    ws2 = wb.create_sheet("工具调用明细")
    _write_sheet(ws2, detail_cols, vals2)
    ws2.freeze_panes = "A2"

    vals4 = []
    for row in rows:
        for b in row.get("_process_blocks", []):
            vals4.append([row["序号"], row["序号"], b["kind"], b["seq"], b["step"],
                          b["text"], b["status"]])
    ws4 = wb.create_sheet(PROCESS_SHEET)
    _write_sheet(ws4, PROCESS_COLUMNS, vals4)
    ws4.freeze_panes = "A2"

    vals5 = []
    for row in rows:
        for it in row.get("_subagents", []):
            u = it.get("usage") or {}
            secs = it.get("seconds")
            vals5.append([
                row["序号"], row["序号"], it.get("key", ""), it.get("label", ""),
                (f"{secs:.1f}" if secs else ""),
                u.get("input_tokens", ""), u.get("output_tokens", ""),
                u.get("cached_input_tokens", ""), u.get("total_tokens", ""),
                len(it.get("tool_calls") or []),
                numbered([c.get("name", "") for c in it.get("tool_calls") or []]),
                numbered(it.get("skills") or []), it.get("status", ""),
                len(it.get("reasoning") or []), it.get("reasoning_chars", 0),
                "\n".join(str(b.get("text") or "") for b in (it.get("reasoning") or [])),
            ])
    ws5 = wb.create_sheet(SUBAGENT_SHEET)
    _write_sheet(ws5, SUBAGENT_COLUMNS, vals5)
    ws5.freeze_panes = "C2"

    vals6 = []
    for row in rows:
        for it in row.get("_subagents", []):
            for i, tc in enumerate(it.get("tool_calls") or [], start=1):
                vals6.append([row["序号"], row["序号"], it.get("key", ""),
                              it.get("label", ""), i, tc.get("name", ""), tc.get("args", ""),
                              tc.get("result", ""), tc.get("error", ""), tc.get("status", "")])
    ws6 = wb.create_sheet(SUBAGENT_TOOL_SHEET)
    _write_sheet(ws6, SUBAGENT_TOOL_COLUMNS, vals6)
    ws6.freeze_panes = "A2"

    diag_cols = [("序号", 6), ("问题", 40), ("事件类型直方图", 60),
                 ("解析失败行", 40), ("stderr 摘要", 70), ("会话轨迹", 50)]
    ws3 = wb.create_sheet("诊断")
    _write_sheet(ws3, diag_cols, [
        [row["序号"], row["问题"][:200],
         json.dumps(row.get("_histogram", {}), ensure_ascii=False),
         "\n".join(row.get("_bad_lines", []))[:2000],
         row.get("_stderr", "")[:3000], row.get("_transcript", "")]
        for row in rows
    ])
    wb.save(path)


# ---------------------------------------------------------------------------
# 单题 → 行
# ---------------------------------------------------------------------------
def _read_text(path: str) -> str:
    if not path or not os.path.exists(path):
        return ""
    with open(path, "rb") as f:
        return f.read().decode("utf-8", errors="replace").strip()


def build_row(rec: dict, info: dict, artifact_root: str, transcript: dict | None,
              sub_items: list[dict], bad_lines: list[str]) -> dict:
    # 用 transcript 补齐/校正（transcript 是本地权威逐条记录）
    if transcript:
        if not info["reasoning"]:
            info["reasoning"] = transcript["reasoning"]
        if not info["model"]:
            info["model"] = transcript["model"]
        if not info["tool_calls"]:
            info["tool_calls"] = transcript["tool_calls"]
        else:
            by_type = {tc.get("item_type"): tc for tc in transcript["tool_calls"]}
            for tc in info["tool_calls"]:
                if not tc["result"]:
                    t = by_type.get(tc["item_type"])
                    if t and t["result"]:
                        tc["result"] = t["result"]
                        tc["status"] = tc["status"] or t["status"]
        if info["usage"]["total_tokens"] == 0:
            info["usage"] = transcript["usage"]
        if not info["thread_id"]:
            info["thread_id"] = transcript["thread_id"]

    tool_calls = info["tool_calls"]
    skills = extract_skills(tool_calls)
    mentioned = extract_mentioned_skills(info["final_output"], tool_calls)
    sub_in, sub_out, spawn_hits = extract_subagents(tool_calls)

    reasoning = [{"step": b.get("step") or "", "text": b.get("text") or ""}
                 for b in info.get("reasoning") or []]
    plan = extract_plan(tool_calls, info.get("todo_items") or [])
    approvals = list(info.get("permission_denials") or [])
    process_blocks = build_process_blocks(reasoning, plan, approvals)

    for it in sub_items:
        it["skills"] = extract_skills(it.get("tool_calls") or [])
        sub_in += [f"[子会话 {it['label']}]\n{it.get('key', '')}"]

    invoked_lower = {s.lower() for s in skills}
    mentioned_only = [s for s in mentioned if s.lower() not in invoked_lower]

    artifacts = ([] if rec.get("_no_artifacts")
                 else collect_artifacts(rec["workdir"], rec.get("_before", {}),
                                        artifact_root, rec["qid"]))
    final_output = info["final_output"] or ""
    if artifacts:
        final_output = (final_output.rstrip() + "\n\n【产物文件】\n"
                        + "\n".join(f"- {p}" for p in artifacts))

    usage = info["usage"]
    err_msgs = list(info.get("errors") or [])
    if rec["spawn_error"]:
        err_msgs.insert(0, rec["spawn_error"])
    if rec.get("attempts", 1) > 1:
        err_msgs.insert(0, f"⚠ 本题经历 {rec['attempts']} 次尝试（前几次为网关瞬时故障）")
    if spawn_hits > len(sub_items):
        err_msgs.append(f"⚠ 检测到 {spawn_hits} 次派生类工具调用，但只确证 "
                        f"{len(sub_items)} 个子会话轨迹")
    if approvals:
        err_msgs.append("⚠ 有工具调用被权限策略拒绝：" + "、".join(dict.fromkeys(approvals)))

    unauth = looks_unauthenticated(final_output) or any(
        looks_unauthenticated(e) for e in (info.get("errors") or []))
    if rec["spawn_error"]:
        status = "启动失败"
    elif rec.get("stalled"):
        # 与另几家 runner 同名同义：事件流静默够久就按现状收工。
        status = "无进展"
        err_msgs.append("⚠ 事件流静默超过活性闸（--idle-stall/--inflight-stall），"
                        "已按现状收工；这一格算没跑好，补跑判据认得出来")
    elif rec["timed_out"]:
        status = "超时"
    elif rec["returncode"] not in (0, None):
        status = f"异常退出({rec['returncode']})"
    elif unauth:
        # 带「配置错误」字样是刻意的：这是**跑批环境**问题（没喂凭证 / 令牌失效），
        # 不是这个平台答不出来。pipeline.status_is_config_fault 按这个字样把它
        # 排除在「平台失败」之外，修好凭证后必须补跑。
        status = "配置错误(未登录)"
        err_msgs.append("⚠ CLI 未获得模型凭证（Authentication required）。WorkBuddy 的凭据"
                        "由主进程经本地 sidecar 通道注入，普通终端拉起的 CLI 拿不到；"
                        "请改用 --backend transcript，或让本脚本经由 WorkBuddy 启动。")
    elif rec.get("gateway_status") and rec["gateway_status"] != "completed":
        status = f"网关未完成({rec['gateway_status']})"
    elif approvals:
        status = "完成(工具被拦)"
    elif needs_clarification(final_output):
        status = "未完成(停在确认)"
        err_msgs.append("⚠ 最终输出仍是向用户的澄清提问，自动续答轮次已用尽；"
                        "可调大 --max-followups 或改 --reply 再跑")
    elif err_msgs:
        status = "完成(有告警)"
    else:
        status = "完成"

    histogram: dict[str, int] = {}
    for t in info.get("item_types") or []:
        histogram[t] = histogram.get(t, 0) + 1

    sub_tokens = sum(int((it.get("usage") or {}).get("total_tokens") or 0) for it in sub_items)
    sub_calls = sum(len(it.get("tool_calls") or []) for it in sub_items)
    sub_seconds = sum(float(it.get("seconds") or 0) for it in sub_items)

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
        "Thread ID": info["thread_id"] or "",
        "轮次": rec.get("rounds", 1),
        "原始事件文件": os.path.abspath(rec["events_path"]),
        "思考块数": len(reasoning),
        "思考字符数": sum(len(b["text"]) for b in reasoning),
        "思考轨迹": "\n\n".join(b["text"] for b in reasoning),
        "Plan来源": ("prompt_simulated"
                     if rec.get("plan_mode") and plan["source"] == "none" else plan["source"]),
        "Plan项数": len(plan.get("items") or []),
        "Plan快照数": plan.get("snapshots", 0),
        "Plan摘要": plan_summary(plan),
        "审批": numbered(approvals),
        "子Agent数": len(sub_items),
        "子AgentToken": sub_tokens if sub_items else "",
        "子Agent工具调用数": sub_calls if sub_items else "",
        "子AgentSkill": (numbered(sorted({s for it in sub_items
                                          for s in (it.get("skills") or [])}))
                         if sub_items else ""),
        "子Agent耗时(秒)": (f"{sub_seconds:.1f}" if sub_items and sub_seconds else ""),
        "模型": info["model"] or "",
        "_subagents": sub_items,
        "_tool_calls": tool_calls,
        "_process_blocks": process_blocks,
        "_histogram": histogram,
        "_bad_lines": bad_lines,
        "_stderr": _read_text(rec["stderr_path"]),
        "_transcript": rec.get("_transcript_path", ""),
    }


# ---------------------------------------------------------------------------
# 归一化 trace 落盘（每题一份，便于程序化复核/横向比对）
# ---------------------------------------------------------------------------
def trace_json_of(row: dict) -> dict:
    """把一行汇总结果整理成结构化完整 trace。"""
    return {
        "qid": f"q{row['序号']:02d}",
        "idx": row["序号"],
        "question": row["问题"],
        "started": row["开始时间"],
        "ended": row["结束时间"],
        "elapsed_seconds": float(row["总耗时(秒)"] or 0.0),
        "status": row["状态"],
        "errors": row["错误信息"],
        "thread_id": row["Thread ID"],
        "rounds": row["轮次"],
        "model": row["模型"],
        "usage": {
            "input_tokens": row["输入Token"],
            "output_tokens": row["输出Token"],
            "cached_input_tokens": row["缓存Token(读)"],
            "cache_write_input_tokens": row["缓存Token(写)"],
            "reasoning_output_tokens": row["推理Token"],
            "total_tokens": row["总Token"],
        },
        "tool_calls": row.get("_tool_calls") or [],
        "reasoning": [{"step": b.get("step", ""), "text": b.get("text", "")}
                      for b in row.get("_process_blocks") or []
                      if b.get("kind") == PROCESS_KIND_REASONING],
        "plan": {"source": row["Plan来源"], "items": row["Plan项数"],
                 "snapshots": row["Plan快照数"], "summary": row["Plan摘要"]},
        "approvals": row["审批"],
        "skills_invoked": row["调用Skill名"],
        "skills_mentioned": row["提及Skill名"],
        "subagents": row.get("_subagents") or [],
        "final_output": row["最终输出"],
        "artifacts": row["产物文件路径"],
        "transcript": row.get("_transcript", ""),
        "events": row.get("原始事件文件", ""),
    }


def write_trace_json(row: dict, run_dir: str) -> str:
    """把一行结果写成 `<run_dir>/qNN.trace.json`。"""
    path = os.path.join(run_dir, f"q{row['序号']:02d}.trace.json")
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(trace_json_of(row), f, ensure_ascii=False, indent=1)
    except OSError:
        pass
    return path


def write_manifest(rows: list[dict], run_dir: str, *, backend: str, source: str,
                   out_path: str) -> str:
    """写 `<run_dir>/manifest.json`：整批运行清单（每题状态与各类产物路径）。"""
    items = []
    for row in rows:
        idx = row["序号"]
        items.append({
            "idx": idx, "qid": f"q{idx:02d}", "question": row["问题"],
            "status": row["状态"], "elapsed_seconds": row["总耗时(秒)"],
            "thread_id": row["Thread ID"], "rounds": row["轮次"],
            "events": row.get("原始事件文件", ""),
            "transcript": row.get("_transcript", ""),
            "trace": os.path.join(run_dir, f"q{idx:02d}.trace.json"),
        })
    manifest = {
        "generated_at": datetime.now().astimezone().isoformat(),
        "backend": backend, "questions_source": source,
        "run_dir": os.path.abspath(run_dir), "out": os.path.abspath(out_path),
        "count": len(items), "items": items,
    }
    path = os.path.join(run_dir, "manifest.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    return path


# ---------------------------------------------------------------------------
# 三种运行后端
# ---------------------------------------------------------------------------
def _cli_creds(args) -> dict:
    """把命令行上的凭证参数整理成 `credential_env()` 认的字典。"""
    return {"auth_token": getattr(args, "auth_token", ""),
            "api_key": getattr(args, "api_key", ""),
            "base_url": getattr(args, "base_url", "")}


def resolve_mcp_config(args) -> str:
    """确定传给 CLI 的 `--mcp-config`。

    优先级：显式 `--mcp-config` > 自动用 WorkBuddy 自己的 `~/.workbuddy/mcp.json`
    （这样 CLI 才带得上 WorkBuddy 的金融数据等连接器）> 空。`--no-mcp` 可关掉自动加载。
    """
    if getattr(args, "no_mcp", False):
        return ""
    explicit = (getattr(args, "mcp_config", "") or "").strip()
    if explicit:
        return explicit
    cand = os.path.join(workbuddy_home(), "mcp.json")
    return cand if os.path.exists(cand) else ""


def _write_meta(run_dir: str, rec: dict) -> None:
    """把每题的运行元信息写盘，供 `--resume` 复原（时间/轮次/thread id 等）。"""
    meta = {
        "qid": rec["qid"], "idx": rec["idx"], "question": rec["question"],
        "started": rec["started"].isoformat(), "ended": rec["ended"].isoformat(),
        "elapsed": rec["elapsed"], "rounds": rec.get("rounds", 1),
        "thread_id": rec.get("thread_id") or "",
        "returncode": rec.get("returncode"), "timed_out": rec.get("timed_out"),
        "stalled": rec.get("stalled", False),
        "spawn_error": rec.get("spawn_error"),
        "attempts": rec.get("attempts", 1), "plan_mode": rec.get("plan_mode", False),
    }
    path = os.path.join(run_dir, f"{rec['qid']}.meta.json")
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)
    except OSError:
        pass


def _load_meta(run_dir: str, qid: str) -> dict | None:
    """读回 `_write_meta()` 写的元信息，拼成 `run_query()` 同形的 rec。"""
    path = os.path.join(run_dir, f"{qid}.meta.json")
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            m = json.load(f)
    except Exception:
        return None
    try:
        started = datetime.fromisoformat(m["started"])
        ended = datetime.fromisoformat(m["ended"])
    except Exception:
        started = ended = datetime.now().astimezone()
    return {
        "qid": qid, "idx": m.get("idx"), "question": m.get("question", ""),
        "workdir": os.path.join(run_dir, qid),
        "events_path": os.path.join(run_dir, f"{qid}.jsonl"),
        "stderr_path": os.path.join(run_dir, f"{qid}.stderr.txt"),
        "started": started, "ended": ended,
        "elapsed": float(m.get("elapsed") or 0.0),
        "returncode": m.get("returncode"), "timed_out": bool(m.get("timed_out")),
        "stalled": bool(m.get("stalled")),
        "spawn_error": m.get("spawn_error"), "t0": 0.0,
        "thread_id": m.get("thread_id") or "",
        "rounds": int(m.get("rounds") or 1), "plan_mode": bool(m.get("plan_mode")),
        "attempts": int(m.get("attempts") or 1), "_before": {},
    }


def run_cli_backend(args, tasks, run_dir, artifact_root) -> list[dict]:
    install = find_workbuddy_install()
    cli = find_codebuddy_cli(install)
    node = find_bundled_node(install)
    prefix, extra_env = _launcher(cli, node, install)
    env = build_cli_env(os.environ.copy(), install, _cli_creds(args))
    env.update(extra_env)
    mcp_config = resolve_mcp_config(args)

    print(f"WorkBuddy 安装 : {install or '(未定位)'}")
    print(f"CLI            : {cli}")
    print(f"启动器         : {' '.join(prefix)}")
    print(f"权限模式       : {args.permission_mode}")
    print(f"MCP 配置       : {mcp_config or '(未加载)'}")
    ids = credential_env(_cli_creds(args))
    print(f"模型凭证       : {'已注入 ' + '、'.join(sorted(ids)) if ids else '未提供（依赖 CLI 自身登录）'}")
    print(f"后端           : cli")

    rows: list[dict] = []
    for i, q in tasks:
        qid = f"q{i:02d}"
        rec = _load_meta(run_dir, qid) if args.resume else None
        if rec is not None and os.path.exists(rec["events_path"]):
            print(f"\n[{qid}] --resume：复用上次结果（{rec['ended'].strftime('%m-%d %H:%M')}，"
                  f"轮次={rec['rounds']}）")
        else:
            rec = {}
            for attempt in range(1, MAX_ATTEMPTS + 1):
                before = snapshot(os.path.join(run_dir, qid))
                rec = run_query(
                    prefix, env, i, q, timeout=args.timeout, run_dir=run_dir,
                    permission_mode=args.permission_mode, model=args.model,
                    additive_dirs=args.add_dir or [], max_followups=args.max_followups,
                    reply=args.reply or None, plan_mode=(i in (args._plan_indices or set())),
                    resume_extra=args.resume_extra or [], mcp_config=mcp_config,
                    idle_stall=args.idle_stall, inflight_stall=args.inflight_stall,
                )
                rec["attempts"] = attempt
                rec["_before"] = before
                events, _ = read_jsonl(rec["events_path"])
                reason = transient_error(rec, classify_stream(events))
                if reason is not None and attempt < MAX_ATTEMPTS:
                    print(f"[{qid}] ⚠ 网关瞬时故障（第 {attempt}/{MAX_ATTEMPTS} 次）："
                          f"{reason} → 重跑")
                    continue
                break
            _write_meta(run_dir, rec)
        rec.setdefault("_before", {})

        events, bad = read_jsonl(rec["events_path"])
        info = classify_stream(events)
        transcript = None
        tpath = None
        if rec.get("thread_id"):
            tpath = find_transcript(rec["thread_id"], rec["workdir"])
            if tpath:
                transcript = parse_transcript(tpath)
        sub_items = collect_subagent_transcripts(os.path.dirname(tpath), rec["t0"]) if tpath else []
        rec["_transcript_path"] = tpath or ""
        rows.append(build_row(rec, info, artifact_root, transcript, sub_items, bad))

        if looks_unauthenticated(info["final_output"]) or any(
                looks_unauthenticated(e) for e in (info.get("errors") or [])):
            print("\n" + "!" * 78)
            print("CLI 未拿到模型凭证（Authentication required）。")
            print("处置（任选其一）：")
            print("  ① 免登录：用本机自定义模型 --model custom-local:<id>"
                  "（见 ~/.workbuddy/models.json）；")
            print("  ② 直接用命令行/env 喂凭证：--auth-token <token>（或 CODEBUDDY_AUTH_TOKEN）、")
            print("     --api-key <key>（或 CODEBUDDY_API_KEY）、--base-url <url>；")
            print("  ③ 先在终端跑一次 `codebuddy` → `/login` 登录，CLI 会把凭证写进 ~/.codebuddy；")
            print("  ④ 不驱动进程，改用 --backend transcript（--transcripts auto）收已有会话。")
            print("!" * 78)
            break
    return rows


def run_transcript_backend(args, tasks, run_dir, artifact_root) -> list[dict]:
    paths: list[str] = []
    auto = not args.transcripts
    for spec in args.transcripts or []:
        s = spec.strip()
        if s.lower() == "auto":
            auto = True
            continue
        if os.path.isdir(s):
            found = sorted(glob.glob(os.path.join(s, "*.jsonl")))
            paths += [p for p in found if not os.path.basename(p).startswith("agent-")]
        else:
            paths.append(s)
    if auto:
        hours = float(getattr(args, "auto_since", 0) or 0)
        since = time.time() - hours * 3600 if hours > 0 else None
        found = discover_transcripts(since=since)
        print(f"自动发现会话轨迹：{len(found)} 个（"
              f"{'最近 %g 小时' % hours if hours else '最近 24 小时'}，按时间升序）")
        if len(found) > len(tasks):
            print(f"  ⚠ 发现数多于题量（{len(tasks)}），只按位置取前 {len(tasks)} 个；"
                  f"建议用 --auto-since 缩小时间窗，或用 --only 指定题号。")
        paths += found
    seen: set[str] = set()
    paths = [p for p in paths if not (p in seen or seen.add(p))]
    if not paths:
        sys.exit("--backend transcript 没有可用的会话轨迹：请用 --transcripts 指定文件/目录，"
                 "或用 --transcripts auto 自动发现（可配 --auto-since <小时>）。")

    rows: list[dict] = []
    for pos, (i, q) in enumerate(tasks):
        if pos >= len(paths):
            break
        path = paths[pos]
        t = parse_transcript(path)
        #: transcript 后端以会话自身为权威：题面取会话里真实的 `<user_query>`，
        #: 取不到再退回 ai-title，最后才用命令行/测试集给的题面。
        real_q = t["user_prompts"][0] if t["user_prompts"] else (t["title"] or q)
        evs, bad = read_jsonl(path)
        ts = [ev.get("timestamp") for ev in evs if ev.get("timestamp")]
        try:
            st_time = datetime.fromtimestamp(min(ts) / 1000).astimezone() if ts \
                else datetime.fromtimestamp(os.path.getmtime(path)).astimezone()
            en_time = datetime.fromtimestamp(max(ts) / 1000).astimezone() if ts else st_time
            elapsed = max(0.0, (max(ts) - min(ts)) / 1000) if ts else 0.0
        except Exception:
            st_time = en_time = datetime.now().astimezone()
            elapsed = 0.0
        info = {
            "thread_id": t["thread_id"], "usage": t["usage"], "tool_calls": t["tool_calls"],
            "final_output": t["final_output"], "errors": t["errors"],
            "reasoning": t["reasoning"], "todo_items": [], "model": t["model"],
            "tools": [], "mcp_servers": [], "item_types": [], "permission_denials": [],
        }
        rec = {
            "qid": f"q{i:02d}", "idx": i, "question": real_q, "workdir": os.path.dirname(path),
            "events_path": path, "stderr_path": "", "started": st_time, "ended": en_time,
            "elapsed": elapsed, "returncode": 0, "timed_out": False, "spawn_error": None,
            "t0": 0, "thread_id": t["thread_id"],
            "rounds": max(1, len(t["user_prompts"])), "plan_mode": False,
            "_before": {}, "_transcript_path": path, "_no_artifacts": True,
        }
        sub_items = collect_subagent_transcripts(os.path.dirname(path), 0)
        rows.append(build_row(rec, info, artifact_root, t, sub_items, bad))
    return rows


# ---------------------------------------------------------------------------
# gateway 后端：借 WorkBuddy 自带的本地 Remote Gateway 跑题
# ---------------------------------------------------------------------------
#: 网关密码可能来自哪个环境变量（脚本不读取/破解 WorkBuddy 的加密凭证）。
GATEWAY_PASSWORD_ENVS = ("WORKBUDDY_GATEWAY_PASSWORD", "CODEBUDDY_GATEWAY_PASSWORD",
                         "WB_GATEWAY_PASSWORD")


def gateway_http(base_url: str, path: str, method: str = "GET", token: str = "",
                 body: dict | None = None, timeout: float = 30.0) -> tuple[int, str]:
    """给网关发一个 JSON 请求，返回 (HTTP 状态码, 响应文本)。"""
    import urllib.error
    import urllib.request

    headers = {"x-codebuddy-request": "1", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base_url.rstrip("/") + path, data=data,
                                 headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def discover_gateway_url() -> str | None:
    """从 `~/.workbuddy/sessions/*.json` 里挑一个仍存活的本地网关端点。"""
    base = os.path.join(workbuddy_home(), "sessions")
    cands: list[tuple[float, str]] = []
    for p in glob.glob(os.path.join(base, "*.json")):
        try:
            with open(p, encoding="utf-8") as f:
                rec = json.load(f)
        except Exception:
            continue
        url = str(rec.get("url") or rec.get("endpoint") or "").rstrip("/")
        if not url.startswith("http"):
            continue
        cands.append((float(rec.get("lastHeartbeat") or rec.get("updatedAt") or 0), url))
    for _ts, url in sorted(cands, reverse=True):
        try:
            st, _ = gateway_http(url, "/api/v1/health", timeout=3.0)
        except Exception:
            continue
        if st == 200:
            return url
    return None


def gateway_stream(base_url: str, token: str, run_id: str, timeout: float,
                   raw_path: str) -> dict:
    """订阅该 run 的 SSE：边收边原样落盘，返回最后一条可解析事件。"""
    import urllib.request

    url = base_url.rstrip("/") + f"/api/v1/runs/{run_id}/stream"
    headers = {"x-codebuddy-request": "1", "Accept": "text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    last: dict = {}
    with open(raw_path, "w", encoding="utf-8") as fo, \
            urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line:
                fo.write(line + "\n")
                fo.flush()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                last = json.loads(payload)
            except json.JSONDecodeError:
                continue
    return last


def find_transcript_of_session(session_id: str) -> str | None:
    """按 sessionId 在本机所有 projects 根下找该会话的 transcript。"""
    if not session_id:
        return None
    for root in transcript_roots():
        hits = sorted(glob.glob(os.path.join(root, "*", f"{session_id}.jsonl")))
        if hits:
            return hits[0]
    return None


def wait_transcript(session_id: str, timeout: float) -> str | None:
    """网关会话的 transcript 是异步落盘的，等它出现；超时则返回最后一次尝试的结果。"""
    t0 = time.time()
    while True:
        p = find_transcript_of_session(session_id)
        if p:
            evs, _ = read_jsonl(p)
            if evs:
                return p
        if time.time() - t0 >= timeout:
            return find_transcript_of_session(session_id)
        time.sleep(1.0)


def run_gateway_backend(args, tasks, run_dir, artifact_root) -> list[dict]:
    """通过 WorkBuddy 本地 Remote Gateway 跑题。

    终端直起 CLI 拿不到模型凭据（由 WorkBuddy 主进程经 sidecar/PAC 通道注入它自己
    spawn 的子进程），但每个会话都有个自带凭据的 `codebuddy --serve` 网关，公开了
    `POST /api/v1/runs` + `GET /api/v1/runs/:id/stream`（SSE）。这里走的就是它。

    回答的权威副本在 SSE（`content.markdown`）；网关会话的 transcript 目前只落
    user 轮次，所以能补的（thread_id / 思考 / 工具 / 用量）才补，补不到的如实留空。
    """
    base_url = (getattr(args, "gateway_url", "") or "").rstrip("/") or discover_gateway_url()
    if not base_url:
        sys.exit("找不到 WorkBuddy 网关端点：请用 --gateway-url 指定，或让 WorkBuddy 起一个"
                 "会话（脚本会从 ~/.workbuddy/sessions/*.json 里自动发现存活端点）。")
    token = (getattr(args, "gateway_password", "")
             or next((os.environ.get(k) for k in GATEWAY_PASSWORD_ENVS
                      if os.environ.get(k)), ""))
    if not token:
        sys.exit("网关需要密码：请用 --gateway-password 指定，或设置环境变量 "
                 + " / ".join(GATEWAY_PASSWORD_ENVS) + "。（密码是 WorkBuddy 主进程内存里"
                 "的随机串、不落盘，脚本不读取/破解它。）")
    st, body = gateway_http(base_url, "/api/v1/auth/login", method="POST",
                            body={"password": token})
    if st != 200:
        sys.exit(f"网关登录失败：HTTP {st} {body[:200]}")

    _, info_body = gateway_http(base_url, "/api/v1/info", token=token)
    try:
        gw_cwd = ((json.loads(info_body) or {}).get("data") or {}).get("cwd") or ""
    except Exception:
        gw_cwd = ""
    settle = float(getattr(args, "gateway_settle", 20.0))
    print(f"网关          : {base_url}")
    print(f"网关工作目录  : {gw_cwd or '(未知)'}")
    print(f"后端          : gateway")

    zero_usage = {"input_tokens": 0, "cached_input_tokens": 0,
                  "cache_write_input_tokens": 0, "output_tokens": 0,
                  "reasoning_output_tokens": 0, "total_tokens": 0}
    rows: list[dict] = []
    for i, q in tasks:
        qid = f"q{i:02d}"
        print(f"\n[{qid}] {q[:70]}...")
        started = datetime.now().astimezone()
        st, body = gateway_http(base_url, "/api/v1/runs", method="POST", token=token,
                                body={"text": q, "sender": {"id": "harness-eval",
                                                            "name": "harness-eval"}})
        if st not in (200, 202):
            print(f"[{qid}] ⚠ 网关拒绝发起 run：HTTP {st} {body[:160]}")
            continue
        try:
            run_id = ((json.loads(body) or {}).get("data") or {}).get("runId") or ""
        except Exception:
            run_id = ""
        if not run_id:
            print(f"[{qid}] ⚠ 网关未返回 runId：{body[:160]}")
            continue
        print(f"[{qid}] runId={run_id}")
        raw_path = os.path.join(run_dir, f"{qid}.gateway.jsonl")
        final = gateway_stream(base_url, token, run_id, timeout=args.timeout,
                               raw_path=raw_path)
        ended = datetime.now().astimezone()
        answer = ((final.get("content") or {}).get("markdown") or "").strip()
        session_id = (final.get("agent") or {}).get("sessionId") or ""
        gw_status = str(final.get("status") or "")
        print(f"[{qid}] status={gw_status or '(空)'} 回答 {len(answer)} 字符  "
              f"耗时 {(ended - started).total_seconds():.1f}s")

        tpath = wait_transcript(session_id, settle)
        t = parse_transcript(tpath) if tpath else None
        errors: list[str] = []
        if not answer:
            errors.append("⚠ 网关未返回回答正文（run 可能被取消或超时）。")
        if gw_status and gw_status != "completed":
            errors.append(f"⚠ 网关返回 status={gw_status}。")
        if not tpath:
            errors.append(f"⚠ 未等到会话 transcript（sessionId={session_id or '(空)'}），"
                          "Token/工具/思考轨迹列为空。")
        info = {
            "thread_id": session_id,
            "usage": ((t or {}).get("usage") or zero_usage),
            "tool_calls": ((t or {}).get("tool_calls") or []),
            "final_output": answer,
            "errors": errors,
            "reasoning": ((t or {}).get("reasoning") or []),
            "todo_items": [], "model": ((t or {}).get("model") or ""),
            "tools": [], "mcp_servers": [], "item_types": [], "permission_denials": [],
        }
        rec = {
            "qid": qid, "idx": i, "question": q,
            "workdir": os.path.dirname(tpath) if tpath else gw_cwd,
            "events_path": raw_path, "stderr_path": "",
            "started": started, "ended": ended,
            "elapsed": (ended - started).total_seconds(),
            "returncode": 0, "timed_out": False, "spawn_error": None,
            "t0": 0, "thread_id": session_id,
            "rounds": len((t or {}).get("user_prompts") or []) or 1,
            "plan_mode": False, "gateway_status": gw_status,
            "_before": {}, "_transcript_path": tpath or "", "_no_artifacts": True,
        }
        sub_items = collect_subagent_transcripts(os.path.dirname(tpath), 0) if tpath else []
        rec["_before"] = {}
        _write_meta(run_dir, rec)
        rows.append(build_row(rec, info, artifact_root, t, sub_items, []))
    return rows


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    ap = argparse.ArgumentParser(description="WorkBuddy 批量测试集全链路 trace 采集")
    ap.add_argument("--backend", default="cli",
                    choices=["cli", "transcript", "gateway"],
                    help="cli=驱动本地 WorkBuddy CLI 自动发题并收全量 trace（需模型凭证）；"
                         "transcript=离线解析已写在本机的会话轨迹（无需凭证）；"
                         "gateway=借 WorkBuddy 本地 Gateway 代跑（需自备网关密码）。默认 cli")
    ap.add_argument("--transcripts", action="append", default=[],
                    help="transcript 后端的会话文件或目录（可多次，按位置对应题号）；"
                         "传 auto（或省略不传）则按修改时间自动发现最近会话；"
                         "题面仍以会话内真实提问为准")
    ap.add_argument("--auto-since", type=float, default=0.0,
                    help="transcript auto 发现的时间窗（小时）；默认 0=最近 24 小时")
    ap.add_argument("--gateway-url", default="",
                    help="gateway 后端的网关地址（如 http://127.0.0.1:60559），"
                         "默认从 ~/.workbuddy/sessions/*.json 自动发现存活端点")
    ap.add_argument("--gateway-password", default="",
                    help="gateway 后端的网关密码（或读环境变量 WORKBUDDY_GATEWAY_PASSWORD / "
                         "CODEBUDDY_GATEWAY_PASSWORD / WB_GATEWAY_PASSWORD）")
    ap.add_argument("--gateway-settle", type=float, default=20.0,
                    help="gateway 后端跑完后等待会话 transcript 落盘的秒数（默认 20）")
    ap.add_argument("--auth-token", default="",
                    help="CLI 模型凭证 Bearer 令牌（透传为 CODEBUDDY_AUTH_TOKEN）")
    ap.add_argument("--api-key", default="",
                    help="CLI 模型 API Key（透传为 CODEBUDDY_API_KEY）")
    ap.add_argument("--base-url", default="",
                    help="CLI 模型端点覆盖（透传为 CODEBUDDY_BASE_URL）")
    ap.add_argument("--mcp-config", default="",
                    help="传给 CLI 的 --mcp-config（文件路径或 JSON 串）；默认自动用 "
                         "~/.workbuddy/mcp.json（WorkBuddy 自带的金融数据等连接器）")
    ap.add_argument("--no-mcp", action="store_true",
                    help="不加载任何 MCP 配置（默认会自动加载 WorkBuddy 的 mcp.json）")
    ap.add_argument("--idle-stall", type=float, default=0.0,
                    help="事件流静默多少秒判「无进展」（0 = 用 runner 默认；跑批管线传 60）")
    ap.add_argument("--inflight-stall", type=float, default=0.0,
                    help="已起步的一步静默多久判卡死；与 --idle-stall 同族（0 = 同 idle）")
    ap.add_argument("--permission-mode", default="bypassPermissions",
                    choices=["acceptEdits", "bypassPermissions", "default", "plan",
                             "dontAsk", "auto"],
                    help="CLI 权限模式（默认 bypassPermissions；HIGH/CRITICAL 仍会拦截）")
    ap.add_argument("--model", default="", help="指定模型 id（默认空=用 WorkBuddy 的 auto）")
    ap.add_argument("--add-dir", action="append", default=[],
                    help="额外允许工具访问的目录（可多次）")
    ap.add_argument("--resume-extra", action="append", default=[],
                    help="透传给 CLI 的额外参数（可多次）")
    ap.add_argument("--node", default="", help="覆盖 node 可执行文件路径")
    ap.add_argument("--timeout", type=int, default=900, help="单题超时秒数（默认 900）")
    ap.add_argument("--max-followups", type=int, default=2,
                    help="最终输出是澄清提问时，在同一会话内自动续答的最大轮数（默认 2）")
    ap.add_argument("--reply", default="", help="自动续答时发送的答复（默认：按推荐项 1 直接执行）")
    ap.add_argument("--only", default="", help="只跑指定题号，如 1,2,3")
    ap.add_argument("--resume", action="store_true",
                    help="断点续跑：run-dir 里已有 qNN.jsonl 的题直接复用，不重跑")
    ap.add_argument("--dry-run", action="store_true",
                    help="只列出题目与配置，不执行、不写 Excel")
    ap.add_argument("--plan-mode", default="none",
                    help="对哪些题开计划模式提示词注入：all / none / 逗号题号。默认 none")
    ap.add_argument("--questions", default="", help="外部题目 JSON 文件（字符串数组）")
    ap.add_argument("--questions-xlsx", default="", help="外部题目 xlsx（取表头为 query 的列）")
    ap.add_argument("--out", default="", help="输出 xlsx 路径")
    ap.add_argument("--run-dir", default="wb_runs", help="运行目录（默认 wb_runs）")
    ap.add_argument("--artifact-dir", default="wb_artifacts", help="产物目录（默认 wb_artifacts）")
    ap.add_argument("--preflight", action="store_true",
                    help="先跑一道探针题（恒生电子最新股价）验证链路")
    args = ap.parse_args()

    if args.node:
        os.environ["WORKBUDDY_NODE"] = args.node

    base = os.path.dirname(os.path.abspath(__file__))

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
        #: 用 utf-8-sig 兼容 Windows 上用 PowerShell `Set-Content -Encoding UTF8`
        #: 写出来的 BOM 头（否则 json.load 会直接报 "Unexpected UTF-8 BOM"）。
        with open(args.questions, encoding="utf-8-sig") as f:
            questions = json.load(f)
        source = f"{args.questions}（{len(questions)} 题）"
    elif xlsx and os.path.exists(xlsx):
        questions = load_questions_from_excel(xlsx)
        source = f"{xlsx} 的 query 列（{len(questions)} 题）"

    selected = None
    if args.only:
        selected = {int(x) for x in re.split(r"[,\s]+", args.only.strip()) if x}
    tasks = [(i, q) for i, q in enumerate(questions, start=1)
             if selected is None or i in selected]

    raw_plan = (args.plan_mode or "none").strip().lower()
    if raw_plan in ("", "none", "0", "false"):
        plan_indices: set[int] = set()
    elif raw_plan in ("all", "1", "true"):
        plan_indices = {i for i, _ in tasks}
    else:
        plan_indices = {int(p) for p in re.split(r"[,\s]+", raw_plan) if p.strip().isdigit()}
    args._plan_indices = plan_indices

    run_dir = os.path.join(base, args.run_dir)
    artifact_root = os.path.join(base, args.artifact_dir)
    os.makedirs(run_dir, exist_ok=True)
    os.makedirs(artifact_root, exist_ok=True)

    print(f"工作目录 : {base}")
    print(f"测试集   : {source}")
    print(f"题量     : {len(tasks)}")
    if plan_indices:
        print(f"计划模式 : {sorted(plan_indices)}")

    if args.dry_run:
        print(f"后端     : {args.backend}")
        print("\n=== dry-run：只列题，不执行 ===")
        for i, q in tasks:
            print(f"  q{i:02d}  {q.splitlines()[0][:80]}")
        print(f"\n运行目录 : {run_dir}")
        print(f"产物目录 : {artifact_root}")
        return 0

    if args.preflight and args.backend == "cli":
        install = find_workbuddy_install()
        cli = find_codebuddy_cli(install)
        node = find_bundled_node(install)
        prefix, extra_env = _launcher(cli, node, install)
        env = build_cli_env(os.environ.copy(), install, _cli_creds(args))
        env.update(extra_env)
        mcp_config = resolve_mcp_config(args)
        print("\n=== 预检：探针题 ===")
        creds = credential_env(_cli_creds(args))
        print(f"凭证注入     : {'、'.join(sorted(creds)) if creds else '无（依赖 CLI 自身登录状态）'}")
        print(f"MCP 配置     : {mcp_config or '(未加载)'}")
        rec = run_query(prefix, env, 0, "恒生电子最新股价", timeout=min(args.timeout, 420),
                        run_dir=run_dir, permission_mode=args.permission_mode,
                        model=args.model, additive_dirs=args.add_dir or [],
                        max_followups=0, reply=None, plan_mode=False,
                        resume_extra=args.resume_extra or [], mcp_config=mcp_config,
                        idle_stall=args.idle_stall, inflight_stall=args.inflight_stall)
        events, _ = read_jsonl(rec["events_path"])
        info = classify_stream(events)
        unauth = (looks_unauthenticated(info["final_output"])
                  or any(looks_unauthenticated(e) for e in info.get("errors") or []))
        if unauth or info.get("is_error") or info.get("errors"):
            print("\n❌ 预检失败：探针题没跑通（CLI 未登录 / 凭证无效 / 请求报错）。")
            for e in info.get("errors") or []:
                print("   " + str(e).splitlines()[0][:160])
            print("   处置：① --model custom-local:<id> 用本机自定义模型免登录；"
                  "② --auth-token / --api-key 喂有效凭证；"
                  "③ 先 `codebuddy` → `/login` 登录一次；④ 改用 --backend transcript。")
            return 2
        ok = [t for t in info["tool_calls"] if t["status"] == "completed" and not t["error"]]
        print(f"\n✅ 预检通过：工具调用 {len(info['tool_calls'])} 次（成功 {len(ok)} 次），"
              f"最终输出 {len(info['final_output'])} 字符。")
        print(f"   事件流：{rec['events_path']}")

    if args.backend == "cli":
        rows = run_cli_backend(args, tasks, run_dir, artifact_root)
    elif args.backend == "transcript":
        rows = run_transcript_backend(args, tasks, run_dir, artifact_root)
    else:
        rows = run_gateway_backend(args, tasks, run_dir, artifact_root)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = args.out or os.path.join(base, f"workbuddy_trace_{stamp}.xlsx")
    write_excel(rows, out_path)
    for row in rows:
        write_trace_json(row, run_dir)
    manifest = write_manifest(rows, run_dir, backend=args.backend, source=source,
                              out_path=out_path)

    done = sum(1 for r in rows if str(r.get("状态", "")).startswith("完成"))
    print(f"\n{'=' * 78}")
    print(f"完成 {len(rows)} 题（状态「完成*」{done} 题）。Excel 已生成：\n  {out_path}")
    print(f"原始事件流：{run_dir}")
    print(f"归一化trace：{os.path.join(run_dir, 'qNN.trace.json')}")
    print(f"运行清单  ：{manifest}")
    print(f"文件产物  ：{artifact_root}")
    return 0 if rows else 1


if __name__ == "__main__":
    sys.exit(main())
