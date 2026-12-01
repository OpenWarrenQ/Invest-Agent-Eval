#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OpenClaw-Codex 批量测试集 · 全链路 Trace 采集脚本
=================================================

与 codex / claude / dsh 各版同一套题集、同一套 Excel 列与 sheet、同样的澄清
续答与产物收集口径。底层执行器是**本机 OpenClaw CLI**，底座是 **codex 插件**
（``plugins.entries.codex`` + ``models.providers.codex.agentRuntime: codex``）：

    openclaw agent --local --json --session-id <sid> --message-file <path>

题面写进文件再走 ``--message-file``，避免 Windows 命令行长度上限；每题一个
独立 session。OpenClaw 本地嵌入模式会把完整轨迹写进
``<state-dir>/agents/<agent>/agent/openclaw-agent.sqlite`` 的
``trajectory_runtime_events`` 表，本脚本从那里取工具调用、token、状态、模型。

**codex 底座的事件形状与原生底座不同**（2026-11-06 实测 OpenClaw 2026.11.1）：
工具调用的入参键从 ``args`` 变成 ``arguments``；工具结果把可读输出放在
``output``（原生底座放 ``result``），并用 ``isError`` / ``status`` 表达成败
（原生底座用 ``success``）。本脚本两种形状都认，见 ``classify_runtime``。
``session.started`` / ``context.compiled`` / ``model.completed`` 里还会带
Codex 的 ``threadId`` / ``turnId``，落进 ``.meta.json`` 备查。

⚠ ``agent --local`` 要求这份 state 目录**没有正在运行的 Gateway**；
另一台 Gateway 也会占用 ``~/.openclaw``，所以跑批前要先 ``openclaw gateway
stop``，否则每题都会以 "A Gateway is running for this state directory" 收场。

为什么不用 ``openclaw agent exec``：它每次新建随机 session，无法同会话续答；
而「停在请选择 1~4」「只交计划」必须同会话续跑。``agent --local`` 支持
``--session-id``，第二次用同一 id 调用就是同一会话的下一轮。

口径：输入Token = 每轮 usage.input 之和（不含缓存）；缓存读/写单列；
总Token = 输入 + 输出 + 缓存读 + 缓存写；Thread ID = OpenClaw session id；
轮次 = 首轮 + 澄清/计划续答轮数。

产物：``openclaw_codex_runs/qNN.jsonl``（轨迹）、``.meta.json``、``.stdout.txt``、
``.stderr.txt``、``qNN_state/``、``qNN_ws/``；文件产物复制到
``openclaw_codex_artifacts/qNN/``。

用法：
    python runners/openclaw_codex_trace_eval.py --only 1,2,3
    python runners/openclaw_codex_trace_eval.py --preflight

依赖：``pip install openpyxl``；OpenClaw CLI 需已安装（或用 OPENCLAW_BIN 指定）。
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    import openpyxl
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
except ImportError:
    sys.exit("缺少依赖：pip install openpyxl")

try:
    import zstandard
except ImportError:  # 老版本 OpenClaw 只写 event_json，不需要它
    zstandard = None

CELL_LIMIT = 32000
RUN_TAG = time.strftime("%m%d-%H%M%S")
MIN_SUBSTANTIVE_CHARS = 200

# ---------------------------------------------------------------------------
# 人设注入自检
# ---------------------------------------------------------------------------
# OpenClaw 插件可以通过 before_prompt_build → appendSystemContext 把 persona.md
# 注入 system prompt。若插件未加载 / 注入被截断，agent 会退化成通用助手，与其
# 它平台不可比，所以每格都要量一次。人设文件必须显式给出才启用自检。


def default_state_dir() -> Path:
    """OpenClaw 全局 state 根（插件注册表在这里，不能覆盖成空目录）。"""
    home = os.environ.get("OPENCLAW_STATE_DIR", "").strip()
    if home:
        return Path(home).expanduser().resolve()
    return (Path.home() / ".openclaw").resolve()
_PERSONA_CACHE: dict[str, int] = {}

IDENTITY_SEED = """# IDENTITY.md - Who Am I?

- **Name:** {name}
- **Creature:** Evaluation Agent (AI)
- **Vibe:** 数据可溯源、假设可质疑、结论可复核
- **Emoji:** \U0001F4CA

_评测预置：本文件由 openclaw_codex_trace_eval.py 写入，用于跳过 OpenClaw 的出生流程。_
"""


def strip_persona_header(text: str) -> str:
    """剥离人设文件开头的 HTML 注释块。"""
    body = text.replace("\ufeff", "").strip()
    if body.startswith("<!--"):
        end = body.find("-->")
        if end >= 0:
            body = body[end + 3:]
    return body.strip()


def load_persona(path_arg: str = "") -> dict[str, Any]:
    """读取待注入的人设正文，返回 {"enabled", "path", "chars"}。"""
    raw = (path_arg or os.environ.get("OPENCLAW_PERSONA_FILE", "")).strip()
    if not raw:
        return {"enabled": False, "path": "", "chars": 0,
                "reason": "未指定人设文件"}
    path = Path(raw).expanduser()
    if not path.is_file():
        return {"enabled": False, "path": str(path), "chars": 0,
                "reason": "人设文件不存在"}
    try:
        stat = path.stat()
    except OSError as exc:
        return {"enabled": False, "path": str(path), "chars": 0,
                "reason": f"人设文件不可读：{exc}"}
    key = f"{path.resolve()}|{stat.st_mtime_ns}|{stat.st_size}"
    chars = _PERSONA_CACHE.get(key)
    if chars is None:
        try:
            chars = len(strip_persona_header(path.read_text(encoding="utf-8")))
        except OSError as exc:
            return {"enabled": False, "path": str(path), "chars": 0,
                    "reason": f"人设文件读取失败：{exc}"}
        _PERSONA_CACHE[key] = chars
    return {"enabled": True, "path": str(path), "chars": chars}


def seed_eval_identity(workdir: Path, name: str) -> bool:
    """预置 IDENTITY.md，阻止 OpenClaw 给全新 workspace 投放 BOOTSTRAP.md。

    OpenClaw 只在 workspaceProfileLooksConfigured() 为假时才 seed 出生流程；
    IDENTITY.md 与模板不同即算「已配置」，因此写它就能跳过出生序列。
    """
    path = workdir / "IDENTITY.md"
    if path.exists():
        return False
    path.write_text(IDENTITY_SEED.replace("{name}", name), encoding="utf-8")
    return True


def persona_verdict(events: list[dict], persona: dict[str, Any],
                    enabled: bool) -> dict[str, Any]:
    """从轨迹里量 system prompt 实际长度，判断人设是否完整注入。"""
    if not enabled:
        return {"enabled": False, "ok": True, "reason": "已关闭自检"}
    if not persona.get("enabled"):
        return {"enabled": False, "ok": True,
                "reason": str(persona.get("reason") or "人设不可用")}
    system_chars = 0
    plugin_ids: list[str] = []
    for event in events:
        etype = str(event.get("type") or "")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        if etype in ("context.compiled", "prompt.submitted") and not system_chars:
            sp = data.get("systemPrompt")
            if isinstance(sp, dict):
                system_chars = int(sp.get("originalChars") or 0)
            elif isinstance(sp, str):
                system_chars = len(sp)
        elif etype == "trace.metadata":
            plugins = data.get("plugins") if isinstance(data.get("plugins"), dict) else {}
            for entry in plugins.get("entries") or []:
                if isinstance(entry, dict) and entry.get("id"):
                    plugin_ids.append(str(entry["id"]))
    need = int(persona.get("chars") or 0)
    if system_chars <= 0:
        # 本题根本没跑出轨迹（启动失败/超时），人设无从判断；
        # 该格已经会按其它原因判不合格，不要再叠一条误报。
        return {"enabled": True, "ok": True, "system_chars": 0,
                "persona_chars": need,
                "plugins_seen": len(plugin_ids), "reason": "未采集到 system prompt"}
    ok = need > 0 and system_chars >= need
    out: dict[str, Any] = {
        "enabled": True, "ok": ok, "system_chars": system_chars,
        "persona_chars": need,
        "plugins_seen": len(plugin_ids),
    }
    if not ok:
        out["reason"] = (f"system prompt 仅 {system_chars} 字符 < 人设 {need} 字符，"
                         f"人设未注入或被截断")
    return out



# ---------------------------------------------------------------------------
# 测试集（12 题，与其它 runner 各版完全一致）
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

PLAN_MODE_PREFIX = (
    "【计划模式】请先输出一份完整的执行计划（分步骤、每步说明用什么工具取什么数），"
    "然后**立即按计划逐步执行并给出最终结果**，不要停下来等我确认。"
    "计划要写全，不要省略。\n\n"
)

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
CLARIFY_PLAN_RE = re.compile(
    r"(创建|生成|拟定|制定|草拟|整理|梳理|列出|输出)[^。！？\n]{0,24}?计划")
CLARIFY_CONFIRM_RE = re.compile(
    r"确认[^。！？\n]{0,12}(后|即|之后|就)[^。！？\n]{0,12}"
    r"(开始|执行|继续|取数|产出|启动|动手|开取|开工)")

DEFAULT_REPLY = (
    "按你给出的推荐方案（第 1 项）直接执行，不用再向我确认；"
    "如果某项工具调用失败，请重试并换等价参数继续，最终直接给出完整结果。"
)
PLAN_CONFIRM_REPLY = (
    "计划已确认，按你给出的计划直接执行，不用再向我确认；"
    "如果某项工具调用失败，请重试并换等价参数继续，最终直接给出完整结果与数据。"
)

TRANSIENT_MARKERS = (
    "请稍等片刻后再试", "额度校验失败", "请稍后重试",
    "消息发送失败", "AI服务调用失败", "invalid_request",
    "rate limit", "too many requests", "429", "502", "503", "504",
    "connection refused", "connection reset", "connection aborted",
    "socket hang up", "econnrefused", "econnreset", "etimedout",
    "网络连接", "网络错误", "服务不可用",
    "启动超时", "启动即退出", "eaddrinuse", "address already in use",
)
CONFIG_REJECT_MARKERS = (
    "unknown field", "invalid_params", "unexpected argument",
    "messages: unexpected role",
)
SMALLTALK_HINTS = (
    "称呼我", "叫什么名字", "我的名字", "头像", "形象设定",
)
RETRIEVAL_TOOL_HINTS = (
    "mcp__", "gildata", "juyuan", "finquery", "findata", "newsdata",
    "dataquery", "search", "browser", "fetch", "web",
)


# ---------------------------------------------------------------------------
# 输出列（与 eval_suite/core/config.py 的 TRACE_* 对齐）
# ---------------------------------------------------------------------------
COLUMNS = [
    ("序号", 6), ("问题", 46), ("开始时间", 20), ("结束时间", 20),
    ("总耗时(秒)", 11), ("输入Token", 11), ("输出Token", 11),
    ("缓存Token(读)", 13), ("缓存Token(写)", 13), ("推理Token", 11),
    ("总Token", 11), ("工具调用数", 10), ("调用工具名", 30),
    ("工具入参", 60), ("工具返回", 60), ("调用Skill名", 26),
    ("提及Skill名", 26), ("子Agent输入", 50), ("子Agent输出", 50),
    ("最终输出", 90), ("产物文件路径", 46), ("状态", 12),
    ("错误信息", 46), ("Thread ID", 38), ("轮次", 8),
    ("原始事件文件", 40), ("思考块数", 10), ("思考字符数", 11),
    ("思考轨迹", 80), ("Plan来源", 16), ("Plan项数", 9),
    ("Plan快照数", 11), ("Plan摘要", 60), ("审批", 40),
    ("子Agent数", 10), ("子AgentToken", 11), ("子Agent工具调用数", 12),
    ("子AgentSkill", 26), ("子Agent耗时(秒)", 13), ("模型", 26),
    ("人设", 22),
]
PROCESS_SHEET = "思考与计划"
PROCESS_COLUMNS = [("序号", 6), ("问题序号", 9), ("类型", 10), ("序", 6),
                   ("步骤", 12), ("内容", 100), ("状态", 12)]
SUBAGENT_SHEET = "子Agent明细"
SUBAGENT_COLUMNS = [
    ("序号", 6), ("问题序号", 9), ("子AgentID", 44), ("标签", 20),
    ("耗时(秒)", 10), ("输入Token", 11), ("输出Token", 11),
    ("缓存Token(读)", 13), ("总Token", 11), ("工具调用数", 10),
    ("工具名", 34), ("Skill", 22), ("状态", 12), ("思考块数", 10),
    ("思考字符数", 11), ("思考轨迹", 60),
]
SUBAGENT_TOOL_SHEET = "子Agent工具调用明细"
SUBAGENT_TOOL_COLUMNS = [
    ("序号", 6), ("问题序号", 9), ("子AgentID", 44), ("子Agent标签", 20),
    ("调用序", 8), ("工具名", 34), ("工具入参", 70), ("工具返回", 70),
    ("错误", 40), ("状态", 12),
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


def clip(s: Any) -> str:
    s = s if isinstance(s, str) else str(s)
    s = _ILLEGAL_IN_CELL.sub("", s)
    s = s.encode("utf-8", "replace").decode("utf-8")
    return s if len(s) <= CELL_LIMIT else s[:CELL_LIMIT] + "\n…[已截断]"


def numbered(items: list[str]) -> str:
    items = [i for i in items if i and str(i).strip()]
    return "\n".join(f"【{i + 1}】{v}" for i, v in enumerate(items))


def _json_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


def load_questions_from_excel(path: str) -> list[str]:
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
# 可执行文件 / 配置定位
# ---------------------------------------------------------------------------
def _npm_openclaw_mjs() -> Path | None:
    candidates: list[Path] = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(Path(appdata) / "npm/node_modules/openclaw/openclaw.mjs")
    candidates.extend([
        Path.home() / ".npm-global/lib/node_modules/openclaw/openclaw.mjs",
        Path("/usr/local/lib/node_modules/openclaw/openclaw.mjs"),
        Path("/opt/homebrew/lib/node_modules/openclaw/openclaw.mjs"),
    ])
    return next((path for path in candidates if path.is_file()), None)


def resolve_openclaw() -> tuple[list[str], str | None]:
    """优先 ``node openclaw.mjs``，避免 Windows 批处理垫片切断多行题面。"""
    explicit = os.environ.get("OPENCLAW_BIN", "").strip()
    if explicit:
        p = Path(explicit)
        if p.suffix.lower() in (".mjs", ".js"):
            return [shutil.which("node") or "node", str(p)], str(p)
        if p.exists():
            return [str(p)], str(p)
        print(f"⚠ OPENCLAW_BIN 指向的文件不存在：{p}", file=sys.stderr)
    mjs = _npm_openclaw_mjs()
    if mjs is not None:
        return [shutil.which("node") or "node", str(mjs)], str(mjs)
    exe = shutil.which("openclaw")
    if exe:
        if exe.lower().endswith((".cmd", ".bat")):
            print(f"⚠ 只找到批处理垫片 {exe}：多行题面可能被 cmd.exe 切断。"
                  "建议设置 OPENCLAW_BIN 指向 openclaw.mjs。", file=sys.stderr)
        return [exe], exe
    sys.exit("找不到 openclaw，请安装 OpenClaw CLI 或用 OPENCLAW_BIN 指定路径。")


def resolve_openclaw_config(explicit: str = "") -> Path | None:
    for raw in (explicit.strip(), os.environ.get("OPENCLAW_CONFIG_PATH", "").strip()):
        if raw:
            return Path(os.path.expandvars(os.path.expanduser(raw)))
    for path in (Path.home() / ".openclaw/openclaw.json",
                 Path.home() / ".openclaw-dev/openclaw.json"):
        if path.is_file():
            return path
    return None


def _model_primary(config_path: Path | None) -> str:
    if config_path is None:
        return ""
    try:
        data = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return ""
    value = (((data.get("agents") or {}).get("defaults") or {}).get("model") or {})
    primary = value.get("primary") if isinstance(value, dict) else value
    return str(primary or "").strip()


def normalize_model_arg(model: str, config_path: Path | None) -> str:
    """把 harness 钉的小写模型 id 补成 OpenClaw 的 ``provider/model``。"""
    raw = (model or "").strip()
    if not raw or "/" in raw:
        return raw
    primary = _model_primary(config_path)
    if "/" in primary:
        return f"{primary.split('/', 1)[0]}/{raw}"
    return raw


# ---------------------------------------------------------------------------
# 进程 / 活性
# ---------------------------------------------------------------------------
def kill_tree(pid: int) -> None:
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


def _agent_db(state_dir: Path, agent: str) -> Path:
    return state_dir / "agents" / agent / "agent" / "openclaw-agent.sqlite"


def _db_snapshot(db: Path, session_id: str) -> tuple[int, int, bool, str]:
    """返回 (最大 seq, 事件数, 是否有未收口的 tool.call, 最后一个事件类型)。"""
    if not db.is_file():
        return -1, 0, False, ""
    try:
        conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=2)
        try:
            row = conn.execute(
                "select max(seq), count(*) from trajectory_runtime_events where session_id=?",
                (session_id,),
            ).fetchone()
            max_seq = int(row[0]) if row and row[0] is not None else -1
            count = int(row[1]) if row and row[1] is not None else 0
            pending = False
            last_type = ""
            if count:
                rows = conn.execute(
                    "select event_json from trajectory_runtime_events "
                    "where session_id=? order by seq desc limit 20",
                    (session_id,),
                ).fetchall()
                seen_result = False
                for (blob,) in rows:
                    try:
                        event = json.loads(blob)
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(event, dict):
                        continue
                    etype = str(event.get("type") or "")
                    if not last_type:
                        last_type = etype
                    if etype == "tool.result":
                        seen_result = True
                    elif etype == "tool.call" and not seen_result:
                        pending = True
                        break
            return max_seq, count, pending, last_type
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError):
        return -1, 0, False, ""


def _wait_process(proc: subprocess.Popen, stdout_path: Path, db: Path,
                  session_id: str, timeout: int, idle_stall: int,
                  inflight_stall: int, startup_grace: int = 300,
                  baseline_seq: int = -1) -> dict[str, Any]:
    t0 = time.time()
    last_activity = t0
    try:
        last_stdout = stdout_path.stat().st_size
    except OSError:
        last_stdout = 0
    last_seq = baseline_seq
    timed_out = False
    stalled = False
    stall_why = ""
    while proc.poll() is None:
        now = time.time()
        try:
            size = stdout_path.stat().st_size
        except OSError:
            size = 0
        seq, count, pending, last_type = _db_snapshot(db, session_id)
        if size != last_stdout or seq > last_seq:
            last_stdout, last_seq = size, seq
            last_activity = now
        if timeout > 0 and now - t0 >= timeout:
            timed_out = True
            kill_tree(proc.pid)
            break
        if seq <= baseline_seq and startup_grace > 0:
            idle_limit = startup_grace
            phase = "本轮启动阶段（尚无新轨迹事件）"
        elif pending:
            idle_limit = inflight_stall
            phase = "工具调用在途"
        elif last_type and last_type not in (
                "model.completed", "trace.artifacts", "session.ended"):
            idle_limit = inflight_stall
            phase = "模型生成/会话收口在途"
        else:
            idle_limit = idle_stall
            phase = "事件流静默"
        if idle_limit > 0 and now - last_activity >= idle_limit:
            stalled = True
            stall_why = f"{phase}超过 {idle_limit}s"
            kill_tree(proc.pid)
            break
        time.sleep(1.0)
    try:
        returncode = proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        kill_tree(proc.pid)
        returncode = proc.wait(timeout=10)
    return {"returncode": returncode, "timed_out": timed_out,
            "stalled": stalled, "stall_why": stall_why,
            "elapsed": time.time() - t0}


def find_json_object(text: str) -> dict[str, Any] | None:
    """从混着日志的 stdout 里找出 OpenClaw 的 JSON envelope。"""
    decoder = json.JSONDecoder()
    for match in re.finditer(r"(?m)^\s*\{", text):
        start = match.start()
        try:
            obj, _end = decoder.raw_decode(text[start:])
        except ValueError:
            continue
        if isinstance(obj, dict) and any(
                key in obj for key in ("payloads", "meta", "ok", "status", "final")):
            return obj
    return None


# ---------------------------------------------------------------------------
# 轨迹解析
# ---------------------------------------------------------------------------
def _decode_event(blob: Any, zblob: Any = None) -> dict[str, Any] | None:
    """解一条事件。OpenClaw 会把大事件压进 event_zstd，event_json 留空。"""
    if blob is None and zblob is not None and zstandard is not None:
        try:
            blob = zstandard.ZstdDecompressor().decompress(zblob)
        except Exception:
            return None
    if blob is None:
        return None
    if isinstance(blob, bytes):
        try:
            blob = blob.decode("utf-8")
        except UnicodeDecodeError:
            return None
    try:
        event = json.loads(blob)
    except (TypeError, ValueError):
        return None
    return event if isinstance(event, dict) else None


def read_trajectory(state_dir: Path, agent: str, session_id: str
                    ) -> tuple[list[dict], list[dict], list[str]]:
    db = _agent_db(state_dir, agent)
    if not db.is_file():
        return [], [], [f"轨迹库不存在：{db}"]
    runtime: list[dict] = []
    transcript: list[dict] = []
    bad: list[str] = []
    try:
        conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=5)
        try:
            for seq, blob in conn.execute(
                    "select seq, event_json from trajectory_runtime_events "
                    "where session_id=? order by seq", (session_id,)):
                event = _decode_event(blob)
                if event is None:
                    bad.append(f"trajectory seq={seq}: 空事件或非法 JSON")
                    continue
                event.setdefault("_seq", seq)
                runtime.append(event)
            try:
                try:
                    rows = conn.execute(
                        "select seq, event_json, event_zstd from transcript_events "
                        "where session_id=? order by seq", (session_id,)).fetchall()
                except sqlite3.Error:
                    rows = [(seq, blob, None) for seq, blob in conn.execute(
                        "select seq, event_json from transcript_events "
                        "where session_id=? order by seq", (session_id,))]
                for seq, blob, zblob in rows:
                    event = _decode_event(blob, zblob)
                    if event is None:
                        bad.append(f"transcript seq={seq}: 空事件或非法 JSON")
                        continue
                    event.setdefault("_seq", seq)
                    transcript.append(event)
            except sqlite3.Error:
                pass
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        bad.append(f"读取轨迹库失败：{type(exc).__name__}: {exc}")
    return runtime, transcript, bad


def _usage_of(payload: Any) -> dict[str, int]:
    usage = payload if isinstance(payload, dict) else {}

    def num(*keys: str) -> int:
        for key in keys:
            value = usage.get(key)
            if isinstance(value, (int, float)):
                return int(value)
        return 0

    inp = num("input", "input_tokens", "inputTokens")
    out = num("output", "output_tokens", "outputTokens")
    cache_read = num("cacheRead", "cache_read", "cached_input_tokens", "cacheReadTokens")
    cache_write = num("cacheWrite", "cache_write", "cache_write_input_tokens")
    reasoning = num("reasoningTokens", "reasoning", "reasoning_tokens",
                    "reasoning_output_tokens")
    total = num("total", "total_tokens", "totalTokens") or (
        inp + out + cache_read + cache_write)
    return {"input": inp, "output": out, "cacheRead": cache_read,
            "cacheWrite": cache_write, "reasoning": reasoning, "total": total}


def _add_usage(total: dict[str, int], part: dict[str, int]) -> None:
    for key in total:
        total[key] += int(part.get(key) or 0)


#: 工具结果里被判为「失败」的 status 取值（大小写不敏感）。
_FAILED_TOOL_STATUS = ("failed", "error", "cancelled", "canceled")


def _tool_result_text(data: dict) -> str:
    """工具结果的可读文本，兼容两种底座的事件形状。

    - 原生底座：``{"success": bool, "result": {...}}``
    - codex 底座：``{"status": ..., "isError": bool, "result": {...}, "output": "..."}``
      其中 ``output`` 是执行器回显的可读文本（真正的「工具返回」），``result``
      只是状态/退出码等元数据；MCP 类工具则回 ``contentItems`` 内容块。
    ``output`` 与 ``result`` 同时存在时两样都记，避免丢掉退出码一类证据。
    """
    parts: list[str] = []
    for key in ("output", "result"):
        value = data.get(key)
        if value not in (None, "", [], {}):
            parts.append(_json_text(value))
    if parts:
        return "\n".join(p for p in parts if p).strip()
    items = data.get("contentItems")
    if items:
        text = _blocks_text(items)
        return text or _json_text(items)
    return ""


def classify_runtime(events: list[dict]) -> dict[str, Any]:
    calls: dict[str, dict[str, Any]] = {}
    ordered: list[dict[str, Any]] = []
    usage = {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0,
             "reasoning": 0, "total": 0}
    errors: list[str] = []
    approvals: list[str] = []
    final_text = ""
    model = ""
    provider = ""
    thread_id = ""
    ended_status = ""
    timed_out = False
    aborted = False
    for event in events:
        etype = str(event.get("type") or "")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        model = str(event.get("modelId") or model)
        provider = str(event.get("provider") or provider)
        # codex 底座把本轮归属的 Codex 线程/回合落在每条事件的 data 里。
        thread_id = str(data.get("threadId") or thread_id)
        if etype == "tool.call":
            call_id = str(data.get("toolCallId") or data.get("id") or
                          f"call-{len(ordered) + 1}")
            # 原生底座用 ``args``，codex 底座用 ``arguments``；两者都可能为 None。
            raw_args = data.get("args")
            if raw_args is None:
                raw_args = data.get("arguments")
            item = {"id": call_id, "name": str(data.get("name") or "unknown"),
                    "args": _json_text(raw_args),
                    "result": "", "error": "", "status": "started"}
            calls[call_id] = item
            ordered.append(item)
        elif etype == "tool.result":
            call_id = str(data.get("toolCallId") or data.get("id") or "")
            item = calls.get(call_id)
            if item is None:
                item = {"id": call_id, "name": str(data.get("name") or "unknown"),
                        "args": "", "result": "", "error": "", "status": "started"}
                calls[call_id] = item
                ordered.append(item)
            item["result"] = _tool_result_text(data)
            # 原生底座用 ``success``，codex 底座用 ``isError`` / ``status``。
            failed = (data.get("isError") is True
                      or data.get("success") is False
                      or str(data.get("status") or "").lower() in _FAILED_TOOL_STATUS)
            if failed:
                item["status"] = "failed"
                error = data.get("error")
                if not error:
                    inner = data.get("result")
                    if isinstance(inner, dict):
                        error = inner.get("error") or inner.get("message")
                item["error"] = (_json_text(error) or item["result"][:1000]
                                 or str(data.get("status") or "failed"))
            else:
                item["status"] = str(data.get("status") or "completed")
        elif etype in ("tool.error", "tool.failed"):
            call_id = str(data.get("toolCallId") or data.get("id") or "")
            item = calls.get(call_id)
            if item is not None:
                item["status"] = "failed"
                item["error"] = _json_text(data.get("error") or data.get("message"))
        elif etype == "model.completed":
            _add_usage(usage, _usage_of(data.get("usage")))
            texts = data.get("assistantTexts")
            if isinstance(texts, list) and texts:
                final_text = "\n".join(str(t) for t in texts if str(t).strip())
            elif isinstance(data.get("assistantText"), str):
                final_text = data["assistantText"]
            if data.get("timedOut") or data.get("idleTimedOut"):
                timed_out = True
            if data.get("aborted"):
                aborted = True
            err = data.get("promptErrorSource") or data.get("error")
            if err:
                errors.append(_json_text(err))
        elif etype == "session.ended":
            ended_status = str(data.get("status") or "")
            if data.get("timedOut") or data.get("idleTimedOut"):
                timed_out = True
            if data.get("aborted"):
                aborted = True
        elif "approval" in etype:
            approvals.append(_json_text(data))
        elif etype == "model.fallback_step":
            err = data.get("error") or data.get("reason")
            if err:
                errors.append(_json_text(err))
    return {"tool_calls": ordered, "usage": usage, "errors": errors,
            "approvals": approvals, "final_output": final_text,
            "model": model, "provider": provider, "thread_id": thread_id,
            "ended_status": ended_status,
            "timed_out": timed_out, "aborted": aborted}


def _blocks_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(_blocks_text(v) for v in value)
    if isinstance(value, dict):
        for key in ("text", "thinking", "reasoning", "content", "summary"):
            if key in value:
                return _blocks_text(value[key])
    return ""


def extract_reasoning(transcript: list[dict]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for event in transcript:
        etype = str(event.get("type") or "").lower()
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        if "thinking" not in etype and "reasoning" not in etype:
            continue
        text = _blocks_text(data)
        if text.strip():
            out.append({"step": etype, "text": text.strip()})
    if out:
        return out
    for event in transcript:
        if str(event.get("type") or "") != "assistant.message":
            continue
        message = (event.get("data") or {}).get("message") or {}
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and str(block.get("type") or "").lower() in (
                    "thinking", "reasoning"):
                text = _blocks_text(block)
                if text.strip():
                    out.append({"step": str(block.get("type")), "text": text.strip()})
    return out


def extract_skills(tool_calls: list[dict]) -> list[str]:
    invoked: list[str] = []
    for call in tool_calls:
        blob = f"{call.get('name', '')} {call.get('args', '')}"
        for match in re.finditer(r"(?:^|[\\/])([A-Za-z0-9_.-]+)[\\/]SKILL\.md", blob):
            name = match.group(1)
            if name not in invoked:
                invoked.append(name)
        if str(call.get("name") or "").lower() in ("skill", "skills", "load_skill"):
            try:
                args = json.loads(call.get("args") or "{}")
            except ValueError:
                args = {}
            name = str((args or {}).get("name") or (args or {}).get("skill") or "")
            if name and name not in invoked:
                invoked.append(name)
    return invoked


def collect_subagents(state_dir: Path, agent: str, parent_session: str
                      ) -> list[dict[str, Any]]:
    """从 OpenClaw 的 subagent_runs / task_runs 补子会话明细。

    没有记录就返回空表；取不到用量也保留一条记录——「派了但取不到量」比静默
    当没派过好。
    """
    state_db = state_dir / "state" / "openclaw.sqlite"
    if not state_db.is_file():
        return []
    parent_key = f"agent:{agent}:explicit:{parent_session}"
    rows: list[dict[str, Any]] = []
    try:
        conn = sqlite3.connect(f"file:{state_db.as_posix()}?mode=ro", uri=True, timeout=3)
        conn.row_factory = sqlite3.Row
        try:
            try:
                found = conn.execute(
                    "select * from subagent_runs where requester_session_key=?",
                    (parent_key,)).fetchall()
            except sqlite3.Error:
                found = []
            for row in found:
                payload: dict[str, Any] = {}
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                except (ValueError, TypeError):
                    payload = {}
                rows.append({
                    "key": str(row["child_session_key"] or row["run_id"] or ""),
                    "label": str(payload.get("label") or payload.get("task")
                                 or payload.get("description") or ""),
                    "status": str(payload.get("status") or ""), "seconds": None,
                    "usage": {}, "tool_calls": [], "skills": [],
                    "reasoning": [], "reasoning_chars": 0,
                })
            try:
                tasks = conn.execute(
                    "select * from task_runs where requester_session_key=?",
                    (parent_key,)).fetchall()
            except sqlite3.Error:
                tasks = []
            known = {r["key"] for r in rows}
            for row in tasks:
                child_key = str(row["child_session_key"] or "")
                if not child_key or child_key in known:
                    continue
                started, ended = row["started_at"] or row["created_at"], row["ended_at"]
                seconds = (max(0.0, (float(ended) - float(started)) / 1000.0)
                           if isinstance(started, (int, float))
                           and isinstance(ended, (int, float)) else None)
                rows.append({
                    "key": child_key, "label": str(row["label"] or row["task"] or ""),
                    "status": str(row["status"] or ""), "seconds": seconds,
                    "usage": {}, "tool_calls": [], "skills": [],
                    "reasoning": [], "reasoning_chars": 0,
                })
                known.add(child_key)
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return rows
    for item in rows:
        sid = str(item["key"]).rsplit(":", 1)[-1]
        runtime, transcript, _bad = read_trajectory(state_dir, agent, sid)
        if not runtime:
            continue
        info = classify_runtime(runtime)
        item["usage"] = {"input_tokens": info["usage"]["input"],
                         "output_tokens": info["usage"]["output"],
                         "cached_input_tokens": info["usage"]["cacheRead"],
                         "total_tokens": info["usage"]["total"]}
        item["tool_calls"] = info["tool_calls"]
        item["skills"] = extract_skills(info["tool_calls"])
        reasoning = extract_reasoning(transcript)
        item["reasoning"] = reasoning
        item["reasoning_chars"] = sum(len(b["text"]) for b in reasoning)
        item["status"] = item["status"] or info["ended_status"]
    return rows


# ---------------------------------------------------------------------------
# 澄清 / 计划确认
# ---------------------------------------------------------------------------
def needs_clarification(text: str) -> bool:
    if not text:
        return False
    for sent in re.split(r"[。；;！!？?\n]", text[-3000:]):
        s = sent.strip()
        if not s:
            continue
        if any(h in s for h in SMALLTALK_HINTS):
            continue
        if not (any(m in s for m in CLARIFY_MARKERS) or CLARIFY_RE.search(s)):
            continue
        if any(h in s for h in CONDITIONAL_HINTS) and len(text) >= MIN_SUBSTANTIVE_CHARS:
            continue
        return True
    return False


def has_retrieval(tool_names: list[str]) -> bool:
    return any(any(hint in str(name or "").lower() for hint in RETRIEVAL_TOOL_HINTS)
               for name in tool_names)


def plan_confirmation_stall(text: str, tool_names: list[str]) -> bool:
    t = (text or "").strip()
    if not t or has_retrieval(tool_names):
        return False
    if not re.search(r"(计划|方案|步骤|口径|框架)", t):
        return False
    for sent in re.split(r"[。；;！!？?\n]", t):
        s = sent.strip()
        if not s or not (CLARIFY_CONFIRM_RE.search(s) or CLARIFY_PLAN_RE.search(s)):
            continue
        if any(h in s for h in CONDITIONAL_HINTS):
            continue
        return True
    return False


# ---------------------------------------------------------------------------
# 单题执行
# ---------------------------------------------------------------------------
def _run_turn(cmd_base: list[str], prompt: str, cwd: Path, env: dict[str, str],
              state_dir: Path, session_id: str, stdout_path: Path,
              stderr_path: Path, timeout: int, idle_stall: int,
              inflight_stall: int, agent: str, model: str = "",
              thinking: str = "", startup_grace: int = 300,
              round_no: int = 1) -> dict[str, Any]:
    # 走 --message-file：题面可能有几十行，Windows 命令行上限约 32K，
    # 直接把长文本塞进 argv 会在 spawn 阶段报 WinError 206；文件同时也是一份
    # 可复核的「这一轮到底发了什么」的留档。
    prompt_path = stdout_path.parent / (
        f"{stdout_path.name.split('.', 1)[0]}.r{max(1, round_no)}.prompt.txt")
    try:
        prompt_path.write_text(prompt, encoding="utf-8")
    except OSError as exc:
        return {"spawn_error": f"写题面文件失败：{type(exc).__name__}: {exc}",
                "returncode": None, "timed_out": False, "stalled": False,
                "stall_why": "", "elapsed": 0.0}
    cmd = [*cmd_base, "--no-color", "agent", "--local", "--json",
           "--session-id", session_id, "--timeout",
           str(max(1, timeout if timeout > 0 else 21600)),
           "--message-file", str(prompt_path)]
    if model:
        cmd += ["--model", model]
    if thinking:
        cmd += ["--thinking", thinking]
    baseline_seq = _db_snapshot(_agent_db(state_dir, agent), session_id)[0]
    with open(stdout_path, "ab") as fo, open(stderr_path, "ab") as fe:
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=fo,
                                    stderr=fe, cwd=str(cwd), env=env)
        except Exception as exc:
            return {"spawn_error": f"{type(exc).__name__}: {exc}",
                    "returncode": None, "timed_out": False, "stalled": False,
                    "stall_why": "", "elapsed": 0.0}
        outcome = _wait_process(proc, stdout_path, _agent_db(state_dir, agent),
                                session_id, timeout, idle_stall, inflight_stall,
                                startup_grace, baseline_seq)
    outcome["spawn_error"] = ""
    return outcome


def _read_envelope(stdout_path: Path) -> dict[str, Any]:
    try:
        text = stdout_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    return find_json_object(text) or {}


def _envelope_final(envelope: dict[str, Any]) -> str:
    payloads = envelope.get("payloads")
    if isinstance(payloads, list):
        parts = []
        for payload in payloads:
            if not isinstance(payload, dict):
                continue
            if payload.get("isError") or payload.get("isReasoning") or payload.get("isCommentary"):
                continue
            text = payload.get("text")
            if isinstance(text, str) and text.strip():
                parts.append(text.rstrip())
        if parts:
            return "\n".join(parts)
    for key in ("final", "text", "finalAssistantVisibleText"):
        if isinstance(envelope.get(key), str) and envelope[key].strip():
            return envelope[key]
    meta = envelope.get("meta") if isinstance(envelope.get("meta"), dict) else {}
    for key in ("finalAssistantVisibleText", "finalAssistantRawText"):
        if isinstance(meta.get(key), str) and meta[key].strip():
            return meta[key]
    return ""


def _envelope_usage(envelope: dict[str, Any]) -> dict[str, int]:
    meta = envelope.get("meta") if isinstance(envelope.get("meta"), dict) else {}
    agent_meta = meta.get("agentMeta") if isinstance(meta.get("agentMeta"), dict) else {}
    usage = envelope.get("usage")
    if not isinstance(usage, dict):
        usage = agent_meta.get("usage")
    return _usage_of(usage)


def _envelope_error(envelope: dict[str, Any]) -> str:
    if not envelope:
        return ""
    if envelope.get("ok") is False:
        error = envelope.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error.get("type") or "")
        return _json_text(error) or "OpenClaw 返回 ok=false"
    status = str(envelope.get("status") or "").lower()
    if status in ("error", "timeout"):
        error = envelope.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error.get("kind") or status)
        return _json_text(error) or status
    meta = envelope.get("meta") if isinstance(envelope.get("meta"), dict) else {}
    if meta.get("aborted") or str(meta.get("stopReason") or "").lower() == "error":
        return str(meta.get("error") or "OpenClaw 会话异常终止")
    return ""


def _envelope_model(envelope: dict[str, Any]) -> str:
    meta = envelope.get("meta") if isinstance(envelope.get("meta"), dict) else {}
    agent_meta = meta.get("agentMeta") if isinstance(meta.get("agentMeta"), dict) else {}
    model = str(agent_meta.get("model") or envelope.get("model") or "").strip()
    provider = str(agent_meta.get("provider") or envelope.get("provider") or "").strip()
    return f"{provider}/{model}" if provider and model and "/" not in model else model


def _transient(rec: dict[str, Any]) -> str | None:
    if rec.get("timed_out") or rec.get("stalled"):
        return None
    error = rec.get("error") or ""
    if not error:
        return None
    low = error.lower()
    if any(marker.lower() in low for marker in CONFIG_REJECT_MARKERS):
        return error
    if len(rec.get("final_output") or "") >= MIN_SUBSTANTIVE_CHARS:
        return None
    if any(marker.lower() in low for marker in TRANSIENT_MARKERS):
        return error
    return None


def run_question(idx: int, question: str, args, cmd_base: list[str],
                 base_env: dict[str, str], run_dir: Path,
                 artifact_dir: Path) -> dict[str, Any]:
    qid = f"q{idx:02d}"
    # 关键：默认**不要**覆盖 OPENCLAW_STATE_DIR。
    # 覆盖后 OpenClaw 的 global 插件源根（~/.openclaw/extensions）会整个消失，
    # 人设插件不加载 → 人设不注入，agent 退化成通用助手。
    # 共用一个 state 根，靠每题独立 session-id / workspace 隔离。
    if args.isolated_state:
        state_dir = (Path(args.state_dir).expanduser().resolve() / f"{qid}_state"
                     if args.state_dir else run_dir / f"{qid}_state")
    else:
        state_dir = (Path(args.state_dir).expanduser().resolve()
                     if args.state_dir else default_state_dir())
    workdir = run_dir / f"{qid}_ws"
    state_dir.mkdir(parents=True, exist_ok=True)
    workdir.mkdir(parents=True, exist_ok=True)
    seed_eval_identity(workdir, args.identity_name)
    persona = load_persona(args.persona_file)

    stdout_path = run_dir / f"{qid}.stdout.txt"
    stderr_path = run_dir / f"{qid}.stderr.txt"
    events_path = run_dir / f"{qid}.jsonl"
    for path in (stdout_path, stderr_path):
        path.write_bytes(b"")

    final: dict[str, Any] = {}
    started = datetime.now()
    question_t0 = time.time()
    for attempt in range(1, max(1, int(args.max_attempts)) + 1):
        session_id = f"oc-eval-{qid}-{RUN_TAG}-a{attempt}"
        env = dict(base_env)
        env["OPENCLAW_STATE_DIR"] = str(state_dir)
        env["OPENCLAW_WORKSPACE_DIR"] = str(workdir)
        prompt = PLAN_MODE_PREFIX + question if args.plan_mode else question
        rounds = 0
        deadline = (time.time() + args.timeout) if args.timeout > 0 else 0.0
        final_text = ""
        tool_names: list[str] = []
        while True:
            remaining = int(deadline - time.time()) if deadline else 0
            if deadline and remaining <= 0:
                turn = {"spawn_error": "", "returncode": None, "timed_out": True,
                        "stalled": False, "stall_why": "", "elapsed": 0.0}
            else:
                turn = _run_turn(cmd_base, prompt, workdir, env, state_dir,
                                 session_id, stdout_path, stderr_path, remaining,
                                 args.idle_stall, args.inflight_stall, args.agent,
                                 args.model, args.thinking, args.startup_grace,
                                 rounds + 1)
            rounds += 1
            runtime, transcript, bad = read_trajectory(state_dir, args.agent, session_id)
            info = classify_runtime(runtime)
            envelope = _read_envelope(stdout_path)
            final_text = info["final_output"] or _envelope_final(envelope) or final_text
            tool_names = [c["name"] for c in info["tool_calls"]]
            error = _envelope_error(envelope) or turn.get("spawn_error") or ""
            if not error and info["errors"]:
                error = " | ".join(info["errors"])
            if turn.get("timed_out"):
                error = error or "单轮超过作答窗口"
            if turn.get("stalled"):
                error = error or turn.get("stall_why") or "无进展"
            final = {"attempt": attempt, "session_id": session_id,
                     "state_dir": state_dir, "workdir": workdir, "runtime": runtime,
                     "transcript": transcript, "bad": bad, "info": info,
                     "envelope": envelope, "error": error, **turn}
            if (turn.get("spawn_error") or turn.get("timed_out")
                    or turn.get("stalled")):
                break
            if rounds > args.max_followups:
                break
            if needs_clarification(final_text):
                prompt = args.reply or DEFAULT_REPLY
                continue
            if plan_confirmation_stall(final_text, tool_names):
                prompt = PLAN_CONFIRM_REPLY
                continue
            break

        final.update({"started": started, "ended": datetime.now(),
                      "rounds": rounds, "final_output": final_text,
                      "elapsed": time.time() - question_t0})
        final["persona"] = persona_verdict(final.get("runtime") or [], persona,
                                           not args.no_persona_check)
        try:
            with open(events_path, "w", encoding="utf-8") as fh:
                for event in final.get("runtime") or []:
                    fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        except OSError as exc:
            print(f"[{qid}] ! 写轨迹失败：{exc}", file=sys.stderr)

        if _transient(final) and attempt < args.max_attempts:
            print(f"[{qid}] ⚠ 瞬时故障（第 {attempt}/{args.max_attempts} 次）："
                  f"{(final.get('error') or '')[:200]} → 重跑该题")
            try:
                if events_path.exists():
                    os.replace(events_path, run_dir / f"{qid}.attempt{attempt}.jsonl")
            except OSError as exc:
                print(f"[{qid}] ! 留档失败：{exc}", file=sys.stderr)
            for path in (stdout_path, stderr_path):
                path.write_bytes(b"")
            continue
        break

    write_meta(run_dir / f"{qid}.meta.json", final, args)
    return build_row(idx, question, final, artifact_dir, args, run_dir)


def build_row(idx: int, question: str, rec: dict[str, Any],
              artifact_root: Path, args, run_dir: Path) -> dict[str, Any]:
    info = rec.get("info") or {}
    runtime = rec.get("runtime") or []
    transcript = rec.get("transcript") or []
    envelope = rec.get("envelope") or {}
    tool_calls = info.get("tool_calls") or []
    usage = info.get("usage") or {}
    if not any(int(usage.get(k) or 0) for k in ("input", "output")):
        env_usage = _envelope_usage(envelope)
        if any(env_usage.values()):
            usage = env_usage
    final_output = rec.get("final_output") or info.get("final_output") or _envelope_final(envelope)
    reasoning = extract_reasoning(transcript)
    skills = extract_skills(tool_calls)
    mentioned = _mentioned_skills(final_output, rec.get("state_dir"), rec.get("workdir"))
    sub_items = collect_subagents(rec["state_dir"], args.agent, rec["session_id"])
    sub_in = [f"[子会话 {item.get('label') or item.get('key')}]" for item in sub_items]
    sub_out = [f"[子会话 {item.get('label') or item.get('key')}]" for item in sub_items]

    artifacts = collect_artifacts(rec["workdir"], rec["started"].timestamp(),
                                  str(artifact_root), f"q{idx:02d}")
    if artifacts:
        final_output = (final_output or "").rstrip() + "\n\n【产物文件】\n" + "\n".join(
            f"- {p}" for p in artifacts)

    errors: list[str] = []
    if rec.get("error"):
        errors.append(str(rec["error"]))
    if rec.get("timed_out"):
        errors.append("⏱ 单题超过作答窗口，进程已终止")
    elif rec.get("stalled"):
        errors.append(f"⏹ 判无进展收工（{rec.get('stall_why') or '事件流静默'}）")
        if "启动阶段" in str(rec.get("stall_why") or ""):
            # 这一格是**冷启动**被闸掉的，不是模型在磨蹭：OpenClaw 要先起 codex
            # app-server、注册 MCP 工具（工作目录里的 mcp_probe/mcp_list/
            # mcp_call*.mjs 与 tools.json 就是这一步写的）、再灌人设。实测首题
            # 要 3~5 分钟，而同批后续题热启动只要 ~25 秒——闸值比冷启动还短就等于
            # 每批必废第一题（20261106-220903 q01：300.4 秒、0 token、0 工具）。
            errors.append("⚠ 启动阶段被闸掉：OpenClaw 冷启动要起 app-server + 注册 MCP "
                          "工具 + 灌人设，首题实测 3~5 分钟；同批后续题热启动约 25 秒。"
                          "调大 --startup-grace（harness_config.toml 的 "
                          "[runners.openclaw_codex].startup_grace）或把 OpenClaw 的 "
                          "codex 底座版本对齐到插件已验证的 0.164.x")
    if rec.get("attempt", 1) > 1:
        errors.insert(0, f"⚠ 本题经历 {rec['attempt']} 次尝试；"
                         f"前 {rec['attempt'] - 1} 次因瞬时故障作废")
    persona = rec.get("persona") or {}
    persona_note = ""
    # system_chars=0 表示这道题根本没跑出轨迹（启动失败/超时），人设无从判断——
    # 这时留空，别写成「0/58351 完整」那种看着像量过的假证据。
    if persona.get("enabled") and int(persona.get("system_chars") or 0) > 0:
        persona_note = (f"{persona.get('system_chars')}/{persona.get('persona_chars')}"
                        f"{' 完整' if persona.get('ok') else ' 截断或缺失'}")
        if not persona.get("ok"):
            errors.append("⚠ " + str(persona.get("reason") or "人设未完整注入")
                          + "（人设插件未加载或 appendSystemContext 被截断）")
            if getattr(args, "strict_persona", False):
                errors.append("⚠ --strict-persona 已开启，本格按不合格处理")

    denied = [c["name"] for c in tool_calls
              if "requires approval" in f"{c.get('error')} {c.get('result')}".lower()
              or "approval policy is never" in f"{c.get('error')} {c.get('result')}".lower()]
    if denied:
        errors.append("⚠ 以下工具因审批策略被拒绝：" + "、".join(dict.fromkeys(denied)))

    if rec.get("spawn_error"):
        status = "启动失败"
    elif rec.get("timed_out"):
        status = "超时"
    elif rec.get("stalled"):
        status = "无进展"
    elif rec.get("returncode") not in (0, None):
        status = f"异常退出({rec['returncode']})"
    elif denied:
        status = "完成(工具被拦)"
    elif needs_clarification(final_output) or plan_confirmation_stall(
            final_output, [c["name"] for c in tool_calls]):
        status = "未完成(停在确认)"
        if plan_confirmation_stall(final_output, [c["name"] for c in tool_calls]):
            errors.append("⚠ 最终输出仍停在「计划待确认」上，本格取数工具可能一次都没调用；"
                          "自动续答轮次已用尽，可调大 --max-followups")
        else:
            errors.append("⚠ 最终输出仍是向用户的澄清提问，自动续答轮次已用尽；"
                          "可调大 --max-followups 或改 --reply")
    elif persona.get("enabled") and not persona.get("ok") \
            and getattr(args, "strict_persona", False):
        status = "人设缺失"
    elif info.get("errors") or (persona.get("enabled") and not persona.get("ok")):
        status = "完成(有告警)"
    else:
        status = "完成"

    histogram: dict[str, int] = {}
    for event in runtime:
        key = str(event.get("type") or "?")
        histogram[key] = histogram.get(key, 0) + 1
    # 只报**模型 id**，不拼 ``provider/model``：模型列是「实跑在哪个模型上」的
    # 观测值，拼上前缀会让控制条件比对（pipeline._same_model）与价目表匹配把
    # ``codex/deepseek-v4.1-flash`` 当成另一个模型，凭空报「与配置不一致」。
    # 底座（provider）与 Codex 线程另落 .meta.json，需要时在那里取证。
    observed_model = info.get("model") or _envelope_model(envelope)
    started = rec.get("started") or datetime.now()
    ended = rec.get("ended") or datetime.now()
    usage_out = {
        "input_tokens": int(usage.get("input") or 0),
        "output_tokens": int(usage.get("output") or 0),
        "cached_input_tokens": int(usage.get("cacheRead") or 0),
        "cache_write_input_tokens": int(usage.get("cacheWrite") or 0),
        "reasoning_output_tokens": int(usage.get("reasoning") or 0),
    }
    usage_out["total_tokens"] = (usage_out["input_tokens"] + usage_out["output_tokens"]
                                 + usage_out["cached_input_tokens"]
                                 + usage_out["cache_write_input_tokens"])
    return {
        "序号": idx, "问题": question,
        "开始时间": started.strftime("%Y-%m-%d %H:%M:%S"),
        "结束时间": ended.strftime("%Y-%m-%d %H:%M:%S"),
        "总耗时(秒)": f"{rec.get('elapsed') or 0:.1f}",
        "输入Token": usage_out["input_tokens"], "输出Token": usage_out["output_tokens"],
        "缓存Token(读)": usage_out["cached_input_tokens"],
        "缓存Token(写)": usage_out["cache_write_input_tokens"],
        "推理Token": usage_out["reasoning_output_tokens"],
        "总Token": usage_out["total_tokens"],
        "工具调用数": len(tool_calls),
        "调用工具名": numbered([c["name"] for c in tool_calls]),
        "工具入参": numbered([c["args"] for c in tool_calls]),
        "工具返回": numbered([c["result"] for c in tool_calls]),
        "调用Skill名": numbered(skills), "提及Skill名": numbered(mentioned),
        "子Agent输入": numbered(sub_in), "子Agent输出": numbered(sub_out),
        "最终输出": final_output, "产物文件路径": numbered(artifacts),
        "状态": status, "错误信息": numbered(errors),
        "Thread ID": rec.get("session_id") or "", "轮次": rec.get("rounds", 1),
        "原始事件文件": str((run_dir / f"q{idx:02d}.jsonl").resolve()),
        "思考块数": len(reasoning),
        "思考字符数": sum(len(b["text"]) for b in reasoning),
        "思考轨迹": "\n\n".join(b["text"] for b in reasoning),
        "Plan来源": "prompt_simulated" if args.plan_mode else "none",
        "Plan项数": 0, "Plan快照数": 0, "Plan摘要": "",
        "审批": numbered(info.get("approvals") or []),
        "子Agent数": len(sub_items),
        "子AgentToken": (sum(int((i.get("usage") or {}).get("total_tokens") or 0)
                            for i in sub_items) or "") if sub_items else "",
        "子Agent工具调用数": (sum(len(i.get("tool_calls") or []) for i in sub_items)
                        if sub_items else ""),
        "子AgentSkill": numbered(sorted({s for i in sub_items
                                         for s in (i.get("skills") or [])})) if sub_items else "",
        "子Agent耗时(秒)": (
            f"{sum(float(i.get('seconds') or 0) for i in sub_items):.1f}"
            if sub_items and any(i.get("seconds") for i in sub_items) else ""),
        "模型": observed_model, "人设": persona_note,
        "_subagents": sub_items, "_tool_calls": tool_calls,
        "_process_blocks": [
            {"kind": PROCESS_KIND_REASONING, "seq": n + 1, "step": b["step"],
             "text": b["text"], "status": ""} for n, b in enumerate(reasoning)],
        "_histogram": histogram, "_bad_lines": rec.get("bad") or [],
        "_stderr": _tail(run_dir / f"q{idx:02d}.stderr.txt"),
        "_rollout": str(_agent_db(rec["state_dir"], args.agent)),
    }


def _mentioned_skills(final_output: str, state_dir: Path | None,
                      workdir: Path | None) -> list[str]:
    names: set[str] = set()
    roots = [Path(__file__).resolve().parent.parent / "skills"]
    if state_dir:
        roots.append(state_dir / "workspace" / "skills")
    if workdir:
        roots.append(workdir / "skills")
    for root in roots:
        if not root.is_dir():
            continue
        try:
            names.update(p.name for p in root.iterdir() if p.is_dir())
        except OSError:
            continue
    return sorted(n for n in names if n and n in (final_output or ""))


def _tail(path: Path, limit: int = 3000) -> str:
    try:
        return path.read_bytes()[-limit:].decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


def collect_artifacts(workdir: Path, t0: float, dest_root: str, qid: str) -> list[str]:
    if not workdir.is_dir():
        return []
    dest = Path(dest_root) / qid
    copied: list[str] = []
    skip_names = {"AGENTS.md", "BOOTSTRAP.md", "IDENTITY.md", "SOUL.md",
                  "USER.md", "MEMORY.md", "TOOLS.md"}
    # OpenClaw 运行时**自己**的 MCP 探查脚本、工具清单与 mcporter 配置：冷启动
    # 阶段由运行时写进工作目录，模型一个字都没写也照样出现（20261106-220903 q01
    # 那一格 0 token、0 工具调用，却"交出"了 9 个文件）。它们不是交付件，而且
    # ``mcp_*.mjs`` 与 ``tmp/mcporter.json`` 里带明文令牌（``Authorization:
    # Bearer <token>``）——收进 02_artifacts等于把凭据当交付件发出去。按名字排掉，
    # 别按目录：模型自己也用 tmp/ 放中间件，整个 tmp/ 排掉会误伤真交付。
    # ⚠️ 读端同源在 ``eval_suite/ingest/runlog.py`` 的 ``_ARTIFACT_SKIP_GLOBS``
    # （老批次的登记表改不动，只能读的时候再排一遍），改一处必须改两处。
    skip_globs = ("mcp_probe*.mjs", "mcp_list*.mjs", "mcp_call*.mjs",
                  "tools.json", "tmp_tools.json", "mcporter.json")
    for root, dirs, files in os.walk(workdir):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__",
                                                ".openclaw", "node_modules")]
        for name in files:
            if name in skip_names or any(fnmatch.fnmatch(name, pat)
                                         for pat in skip_globs):
                continue
            src = Path(root) / name
            try:
                if src.stat().st_mtime < t0 - 2:
                    continue
            except OSError:
                continue
            dst = dest / src.relative_to(workdir)
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(src, dst)
                copied.append(str(dst.resolve()))
            except OSError as exc:
                print(f"  ! 复制产物失败 {src}: {exc}", file=sys.stderr)
    return copied


# ---------------------------------------------------------------------------
# Excel
# ---------------------------------------------------------------------------
def _write_header(ws, columns) -> None:
    for c, (title, width) in enumerate(columns, start=1):
        cell = ws.cell(row=1, column=c, value=title)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER
        ws.column_dimensions[get_column_letter(c)].width = width
    ws.row_dimensions[1].height = 26


def write_excel(rows: list[dict], path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "汇总"
    _write_header(ws, COLUMNS)
    ws.freeze_panes = "C2"
    for r, row in enumerate(rows, start=2):
        for c, (title, _width) in enumerate(COLUMNS, start=1):
            cell = ws.cell(row=r, column=c, value=clip(row.get(title, "")))
            cell.alignment = WRAP_TOP
            cell.border = BORDER
        ws.row_dimensions[r].height = 150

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
            for c, value in enumerate(vals, start=1):
                cell = ws2.cell(row=r, column=c, value=clip(value))
                cell.alignment = WRAP_TOP
                cell.border = BORDER
            r += 1

    ws3 = wb.create_sheet(PROCESS_SHEET)
    _write_header(ws3, PROCESS_COLUMNS)
    ws3.freeze_panes = "A2"
    r = 2
    for row in rows:
        for block in row.get("_process_blocks", []):
            vals = [row["序号"], row["序号"], block["kind"], block["seq"],
                    block["step"], block["text"], block["status"]]
            for c, value in enumerate(vals, start=1):
                cell = ws3.cell(row=r, column=c, value=clip(value))
                cell.alignment = WRAP_TOP
                cell.border = BORDER
            r += 1

    ws4 = wb.create_sheet(SUBAGENT_SHEET)
    _write_header(ws4, SUBAGENT_COLUMNS)
    ws4.freeze_panes = "C2"
    r = 2
    for row in rows:
        for item in row.get("_subagents", []):
            usage = item.get("usage") or {}
            seconds = item.get("seconds")
            vals = [
                row["序号"], row["序号"], item.get("key", ""), item.get("label", ""),
                f"{seconds:.1f}" if seconds else "",
                usage.get("input_tokens", ""), usage.get("output_tokens", ""),
                usage.get("cached_input_tokens", ""), usage.get("total_tokens", ""),
                len(item.get("tool_calls") or []),
                numbered([c.get("name", "") for c in item.get("tool_calls") or []]),
                numbered(item.get("skills") or []), item.get("status", ""),
                len(item.get("reasoning") or []), item.get("reasoning_chars", 0),
                "\n".join(str(b.get("text") or "") for b in item.get("reasoning") or []),
            ]
            for c, value in enumerate(vals, start=1):
                cell = ws4.cell(row=r, column=c, value=clip(value))
                cell.alignment = WRAP_TOP
                cell.border = BORDER
            r += 1

    ws5 = wb.create_sheet(SUBAGENT_TOOL_SHEET)
    _write_header(ws5, SUBAGENT_TOOL_COLUMNS)
    ws5.freeze_panes = "A2"
    r = 2
    for row in rows:
        for item in row.get("_subagents", []):
            for i, tc in enumerate(item.get("tool_calls") or [], start=1):
                vals = [row["序号"], row["序号"], item.get("key", ""),
                        item.get("label", ""), i, tc.get("name", ""),
                        tc.get("args", ""), tc.get("result", ""),
                        tc.get("error", ""), tc.get("status", "")]
                for c, value in enumerate(vals, start=1):
                    cell = ws5.cell(row=r, column=c, value=clip(value))
                    cell.alignment = WRAP_TOP
                    cell.border = BORDER
                r += 1

    ws6 = wb.create_sheet("诊断")
    diag_cols = [("序号", 6), ("问题", 40), ("事件类型直方图", 60),
                 ("解析失败行", 40), ("stderr 摘要", 70), ("轨迹文件", 50)]
    _write_header(ws6, diag_cols)
    for r, row in enumerate(rows, start=2):
        vals = [row["序号"], row["问题"][:200],
                json.dumps(row.get("_histogram", {}), ensure_ascii=False),
                "\n".join(row.get("_bad_lines", []))[:2000],
                row.get("_stderr", "")[:3000], row.get("_rollout", "")]
        for c, value in enumerate(vals, start=1):
            cell = ws6.cell(row=r, column=c, value=clip(value))
            cell.alignment = WRAP_TOP
            cell.border = BORDER
    wb.save(path)


def write_meta(path: Path, rec: dict[str, Any], args) -> None:
    status = "failed"
    if rec.get("returncode") == 0 and not rec.get("timed_out") and not rec.get("stalled"):
        status = "completed"
    if rec.get("timed_out"):
        status = "timeout"
    info = rec.get("info") or {}
    model = info.get("model") or _envelope_model(rec.get("envelope") or {})
    payload = {
        "sessionRow": {"id": rec.get("session_id"), "status": status, "model": model,
                       "error": {"message": rec.get("error") or ""}
                       if rec.get("error") else None},
        "sessionSettled": True,
        "sessionAborted": bool(rec.get("info", {}).get("aborted")),
        "timedOut": bool(rec.get("timed_out")),
        "spawnError": rec.get("spawn_error") or "",
        "rounds": rec.get("rounds", 1), "model": model,
        # 底座证据：codex 插件的 provider 与它分配的 Codex 线程/回合。
        "provider": info.get("provider") or "",
        "codexThreadId": info.get("thread_id") or "",
        "stateDir": str(rec.get("state_dir") or ""),
    }
    try:
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        print(f"! 写 meta 失败 {path}: {exc}", file=sys.stderr)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="OpenClaw-Codex 批量测试集全链路 trace 采集")
    ap.add_argument("--questions", default="", help="JSON 字符串数组形式的题目")
    ap.add_argument("--questions-xlsx", default="", help="题集 xlsx（表头 query 列）")
    ap.add_argument("--out", default="", help="汇总 xlsx 路径")
    ap.add_argument("--run-dir", default="", help="原始事件与 state 目录")
    ap.add_argument("--artifact-dir", default="", help="文件产物目录")
    ap.add_argument("--only", default="", help="只跑这些题号（1-based，逗号分隔）")
    ap.add_argument("--timeout", type=int, default=0,
                    help="单题作答窗口（秒）；0=不限墙钟，交给活性闸")
    ap.add_argument("--idle-stall", type=int, default=60,
                    help="事件流静默多少秒判无进展（0=关闭）")
    ap.add_argument("--inflight-stall", type=int, default=600,
                    help="工具调用在途时的静默上限（0=关闭）")
    ap.add_argument("--startup-grace", type=int, default=300,
                    help="首轮启动阶段（尚无轨迹事件）的静默上限（秒，0=关闭）")
    ap.add_argument("--max-followups", type=int, default=2,
                    help="澄清/计划确认最多续答几轮")
    ap.add_argument("--reply", default="", help="澄清续答文本（默认用内置推荐方案）")
    ap.add_argument("--plan-mode", default="none",
                    help="计划模式注入：none / all / 逗号题号")
    ap.add_argument("--model", default="", help="钉模型（provider/model 或 model id）")
    ap.add_argument("--agent", default="main", help="OpenClaw agent id（默认 main）")
    ap.add_argument("--config", default="", help="OpenClaw 配置文件（默认自动发现）")
    ap.add_argument("--state-dir", default="",
                    help="OpenClaw state 根目录（默认 ~/.openclaw，插件注册表所在）")
    ap.add_argument("--isolated-state", action="store_true",
                    help="每题独立 state 目录（会丢掉 global 插件，人设无法注入）")
    ap.add_argument("--thinking", default="", help="thinking level（透传 OpenClaw）")
    ap.add_argument("--max-attempts", type=int, default=3,
                    help="单题最多尝试次数（只对瞬时故障生效）")
    ap.add_argument("--preflight", action="store_true",
                    help="先跑一道探针题，验证取数链路")
    ap.add_argument("--dry-run", action="store_true", help="只打印命令，不执行")
    ap.add_argument("--persona-file", default="",
                    help="人设文件路径；不指定则不注入人设、也不做注入自检")
    ap.add_argument("--identity-name", default="Eval Agent",
                    help="写入 workspace IDENTITY.md 的名字，用于跳过出生流程")
    ap.add_argument("--no-persona-check", action="store_true",
                    help="关闭「人设是否完整注入」自检")
    ap.add_argument("--strict-persona", action="store_true",
                    help="人设缺失/截断时把该格判为不合格（默认只告警）")
    return ap


def _select_questions(args) -> list[str]:
    if args.questions:
        try:
            data = json.loads(args.questions)
        except ValueError as exc:
            sys.exit(f"--questions 不是合法 JSON：{exc}")
        if not isinstance(data, list):
            sys.exit("--questions 必须是 JSON 数组")
        return [str(q) for q in data]
    if args.questions_xlsx:
        return load_questions_from_excel(args.questions_xlsx)
    # 优先 ASCII 名，历史名「测试集.xlsx」仍作为兼容回退。
    for candidate in (Path(__file__).resolve().parent / "testset.xlsx",
                      Path(__file__).resolve().parent / "测试集.xlsx",
                      Path.cwd() / "testset.xlsx",
                      Path.cwd() / "测试集.xlsx"):
        if candidate.is_file():
            return load_questions_from_excel(str(candidate))
    return list(QUESTIONS)


def _plan_indices(raw: str, tasks: list[tuple[int, str]]) -> set[int]:
    text = (raw or "none").strip().lower()
    if text in ("", "none", "0", "false"):
        return set()
    if text in ("all", "1", "true"):
        return {i for i, _q in tasks}
    return {int(p) for p in re.split(r"[,\s]+", text) if p.strip().isdigit()}


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    args = build_parser().parse_args()
    base = Path(__file__).resolve().parent
    run_dir = (Path(args.run_dir).expanduser().resolve()
               if args.run_dir else base / "openclaw_codex_runs")
    artifact_dir = (Path(args.artifact_dir).expanduser().resolve()
                    if args.artifact_dir else base / "openclaw_codex_artifacts")
    run_dir.mkdir(parents=True, exist_ok=True)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    args.run_dir = str(run_dir)

    questions = _select_questions(args)
    selected = None
    if args.only.strip():
        selected = {int(p) for p in re.split(r"[,\s]+", args.only.strip())
                    if p.strip().isdigit()}
    tasks = [(i, q) for i, q in enumerate(questions, start=1)
             if selected is None or i in selected]
    if not tasks:
        sys.exit("没有选中任何题目")
    plan_indices = _plan_indices(args.plan_mode, tasks)

    cmd_base, exe = resolve_openclaw()
    config_path = resolve_openclaw_config(args.config)
    env = dict(os.environ)
    if config_path is not None:
        env["OPENCLAW_CONFIG_PATH"] = str(config_path)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    if args.model:
        args.model = normalize_model_arg(args.model, config_path)
    print(f"OpenClaw-Codex : {exe}")
    print(f"配置文件 : {config_path or '（OpenClaw 自动发现）'}")
    print(f"题目     : {len(tasks)} 道；运行目录 {run_dir}")
    if args.model:
        print(f"钉模型   : {args.model}")

    if args.dry_run:
        for i, q in tasks:
            print(f"[q{i:02d}] {q[:80]}")
        return 0

    if args.preflight:
        print("\n=== 预检：验证 OpenClaw-Codex 取数链路 ===")
        probe = argparse.Namespace(**vars(args))
        probe.plan_mode = False
        rec = run_question(0, "恒生电子最新股价", probe, cmd_base, env,
                           run_dir, artifact_dir)
        ok_calls = [c for c in rec.get("_tool_calls") or []
                    if c.get("status") not in ("failed", "started")]
        if rec.get("状态") not in ("完成", "完成(有告警)") or not ok_calls:
            print(f"❌ 预检失败：状态={rec.get('状态')}，"
                  f"成功工具调用={len(ok_calls)}")
            if rec.get("错误信息"):
                print(str(rec["错误信息"])[:1000])
            return 2
        print(f"✅ 预检通过：工具调用 {len(rec.get('_tool_calls') or [])} 次，"
              f"最终输出 {len(rec.get('最终输出') or '')} 字符。")
        return 0

    rows: list[dict[str, Any]] = []
    for i, q in tasks:
        print(f"[q{i:02d}] 开跑：{q.splitlines()[0][:60]}")
        args_for_q = argparse.Namespace(**vars(args))
        args_for_q.plan_mode = i in plan_indices
        row = run_question(i, q, args_for_q, cmd_base, env, run_dir, artifact_dir)
        rows.append(row)
        print(f"[q{i:02d}] {row['状态']} · {row['总耗时(秒)']}s · "
              f"{row['总Token']} tokens · {row['工具调用数']} 次工具")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = (Path(args.out).expanduser().resolve() if args.out
                else base / f"openclaw_codex_trace_{stamp}.xlsx")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    write_excel(rows, out_path)
    print(f"\n{'=' * 78}")
    print(f"完成 {len(rows)} 题。Excel 已生成：\n  {out_path}")
    print(f"原始事件流：{run_dir}")
    print(f"文件产物  ：{artifact_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
