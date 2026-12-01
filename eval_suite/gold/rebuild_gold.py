"""按**当批运行时点**重新取数，生成该批的动态 Gold。

## 为什么需要这个

冻结 Gold 的 ``as_of`` 是 **2026-09-15 14:23**（LEG-017 记恒生电子 20.13 元、
昨收 20.38）。而评测批次跑在 10-08 / 10-09 / 10-10，三家回答的是各自
``run_as_of`` 当天的最新行情——**都是对的**。

冻结资产的 ``gold_contract.runtime_modes`` 把这件事说得很清楚：12 题里
**11 题是 ``shared_three_base_batch_snapshot``**，即 Gold 是**运行时动态**的，
**必须绑定该次运行的 run_as_of**。冻结包里只有 9-15 那一批，拿它判 10 月的
答案会把三家全判成错——而这从输出上看不出来。

所以：**Gold 必须按批重取**。本脚本就是那个重取器。

## 做法

对每一题，按该批 ``batch_as_of`` 组装取数问句，独立调用聚源 MCP
（``FinQuery`` / ``SmartStockSelection`` / ``AnnouncementData`` / ``WebSearch`` …），
把返回的原始表原样存下来，再从中抽**可逐字核对的要点**。

三条纪律：

- **独立取数**：只打 MCP，不读任何被测平台的回答。Gold 与答案必须同源不同路。
- **不猜**：取到什么记什么。MCP 没返回的字段记进 ``missing``，不留空编制。
- **可追溯**：附 ``tool_calls``（工具名、入参、返回 sha256），让每一条 Gold 事实
  都能回到它的那次调用。

## 产物

``eval_out/<batch>/03_compiled_assets/gold_override/<task_id>.json``——**不改冻结包**。
冻结资产是交付基线，动它会让 ``content_sha256`` 失效、历史批次无法复现。
override 是**这一批的**增量，报告里要标出来源。

## 用法

    python -m eval_suite.gold.rebuild_gold --run-dir eval_out/<批次目录>
    python -m eval_suite.gold.rebuild_gold --run-dir <dir> --only LEG-017,LEG-027
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from eval_suite.core import config

#: 外部行情 / 金融数据 MCP 端点。
#:
#: **必须由部署方通过环境变量 ``GILDATA_MCP_URL`` 提供**（含鉴权参数的完整 URL）。
#: 仓库不内置任何内部地址或令牌；未配置时 :func:`mcp_call` 会返回明确的错误，
#: 需要独立重拓 Gold 的题目会被标记为失败，而不会静默使用来路不明的数据源。
GILDATA_MCP_URL = os.environ.get("GILDATA_MCP_URL", "").strip()

#: 每题取数问句模板。``{d}`` 替换成该批的**基准日**（``batch_as_of`` 的日期）。
#:
#: **措辞跟题面走，不要钉死日期**。第一版我把 LEG-027 写成「筛选 2026-10-10
#: 收盘数据」（批跑在周六），MCP 就真按周六筛，返回 0 只——而三家回答的是
#: 「最近一个完整交易日」即 10-09。题面本身写的就是相对措辞，Gold 取数必须
#: 用同样的相对措辞，让数据源自己去定位交易日；钉死日期等于把「怎么解释交易日」
#: 这个考点替被测方答了。
#:
#: 只覆盖**需要当期事实**的题；``LEG-054`` 是静态题，Gold 就是题面，不在此列。
RETRIEVAL_PLAN: dict[str, list[dict[str, str]]] = {
    "LEG-017": [
        # 显式日期 + ``date_pinned``：``FinQuery`` 对「最新/不晚于」会走实时行情，
        # 补跑时拿到的是**今天**的价，与当时答案不同期。写成具体日期才会命中
        # 「股票日行情」；非交易日由 ``rebuild_task`` 往前找最近交易日。
        {"tool": "FinQuery", "date_pinned": True,
         "query": "查询恒生电子600570.SH在{d}的收盘价、昨收、涨跌幅、成交额、换手率、总市值，并注明数据对应的交易日期"},
    ],
    "LEG-019": [
        {"tool": "FinQuery",
         "query": "查询招商轮船601872.SH历年现金分红派息记录，含报告期、预案公告日、每10股派息金额"},
    ],
    "LEG-027": [
        # 问句必须精简。第一版写成整句业务描述（「按最近一个完整交易日……
        # 说明筛选结果数量与是否截断」），SmartStockSelection 返回空表
        # （``table_markdown: ""``）——把「是否截断」这类**元问题**塞进筛选问句，
        # 会让筛选器解析失败。改成纯条件句后立刻返回 886 只。
        #
        # 但也**不能只写「最新交易日」**：补跑旧批次时它会按今天取数，Gold 与
        # 当时答案就不是同一交易日。用「不晚于{d}」让数据源自己定位交易日，
        # 既避开周末/节假日，又钉住本批时点（2026-10-27 实测返回 987 只）。
        {"tool": "SmartStockSelection",
         "query": "A股 市盈率PE(TTM) 大于0 小于20倍 剔除ST股 停牌 最近一个完整交易日（不晚于{d}）收盘"},
    ],
    "LEG-033": [
        # 同上：指数也走「指数日行情」才拿得到历史点位；带上聚源代码是必需的
        # （只写指数名会退回「指数实时行情」，返回今天的数据）。
        {"tool": "FinQuery", "date_pinned": True,
         "query": "查询上证指数000001.SH、深证成指399001.SZ、创业板指399006.SZ、科创50 000688.SH在{d}的收盘点位、昨收、涨跌幅、成交额"},
        # 涨跌家数与两市总成交额是另一张表（``市场涨跌停家数`` /
        # ``股票市场交易统计``），指数日行情里没有；不补这一条，回答里
        # 半数的数字会被判成「Gold 里找不到」。
        {"tool": "FinQuery", "date_pinned": True,
         "query": "查询{d}沪深两市成交额、上涨家数、下跌家数、平盘家数"},
        # 分市场口径（沪市/深市各自的成交额与涨跌家数）。回答常按交易所分别
        # 报数，只有合计值会对不上。
        {"tool": "FinQuery", "date_pinned": True,
         "query": "查询{d}沪市、深市成交额、上涨家数、下跌家数"},
    ],
    "LEG-038": [
        {"tool": "AnnouncementData",
         "query": "恒生电子600570.SH在最近一个月内（截至{d}）发布的公告，按事项类型分类，列出标题与披露日期"},
    ],
    "LEG-001": [
        {"tool": "FinQuery",
         "query": "查询阿里巴巴最新财报期的收入、经营利润、净利润、调整后EBITA、资本开支、自由现金流，注明报告期与披露日期"},
    ],
    "NEW-003": [
        {"tool": "FinQuery",
         "query": "查询宁德时代300750和比亚迪002594最近8个季度的单季营业收入与归母净利润"},
    ],
    "PRE-002": [
        # 同理踩过坑：写成「龙虎榜数据，包括机构席位与游资席位的买卖动向与净买入
        # 金额」时 FinQuery 返回的是**全市场资金流向汇总**（小单/中单/大单/超大单，
        # 与龙虎榜无关）。龙虎榜的权威落点是 SmartStockSelection 的「龙虎榜」
        # 筛选器，返回逐股 75 条，含上榜原因与榜单类型。
        {"tool": "SmartStockSelection",
         "query": "最近一个交易日 龙虎榜 机构净买入 股票"},
    ],
    "V22-013": [
        {"tool": "AnnouncementData",
         "query": "宁德时代300750最近一期投资者关系活动记录表，含披露日期、编号与页数"},
    ],
    "V22-020": [
        {"tool": "SmartFundSelection",
         "query": "筛选纯半导体行业ETF，要求最近一个完整交易日（不晚于{d}）成交额大于5亿元、最新跟踪误差小于0.2%，返回代码、规模、成交额与跟踪误差"},
    ],
    "IRAB-001": [
        {"tool": "WebSearch",
         "query": "AI Agent 对海外互联网广告与支付价值链的冲击，2026年进展与数据"},
    ],
}


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def mcp_call(tool: str, arguments: dict[str, Any], *, timeout: int = 240) -> dict[str, Any]:
    """调一次外部数据 MCP，返回 ``{ok, text, error}``。不抛异常，让调用方决定怎么处理。"""
    if not GILDATA_MCP_URL:
        return {"ok": False, "text": "",
                "error": "未配置 GILDATA_MCP_URL（含鉴权参数的 MCP 端点）"}
    body = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }).encode("utf-8")
    req = urllib.request.Request(
        GILDATA_MCP_URL, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Accept": "application/json, text/event-stream"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return {"ok": False, "text": "", "error": f"HTTP {exc.code}"}
    except Exception as exc:  # 网络、超时、解析
        return {"ok": False, "text": "", "error": f"{type(exc).__name__}: {exc}"}

    if payload.get("error"):
        return {"ok": False, "text": "", "error": json.dumps(payload["error"], ensure_ascii=False)}

    parts: list[str] = []
    for item in (payload.get("result") or {}).get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            parts.append(str(item.get("text") or ""))
    text = "\n".join(parts)
    return {"ok": bool(text.strip()), "text": text, "error": "" if text.strip() else "空返回"}


def _date_candidates(base_date: str, days: int = 14) -> list[str]:
    """``date_pinned`` 计划要试的日期：基准日 + 之前的工作日（最多 ``days`` 天）。

    周一到周五不一定都是交易日（国庆、春节），所以由调用方按「返回里有没有
    这个日期」决定要不要继续往前找；这里只负责给出候选顺序，不猜节假日。
    """
    from datetime import date as _date, timedelta

    try:
        y, m, d = (int(part) for part in base_date.split("-")[:3])
        start = _date(y, m, d)
    except (TypeError, ValueError):
        return [base_date]
    out: list[str] = []
    for offset in range(days):
        day = start - timedelta(days=offset)
        if day.weekday() < 5:
            out.append(day.isoformat())
    return out or [base_date]


def rebuild_task(
    task_id: str, base_date: str, *, dry_run: bool = False
) -> dict[str, Any]:
    """按 ``base_date`` 重取一题的 Gold。返回该题 override 的完整记录。"""
    plan = RETRIEVAL_PLAN.get(task_id)
    if not plan:
        return {"task_id": task_id, "status": "skipped",
                "reason": "静态题或未列入重取计划（Gold 不随时点变化）",
                "calls": [], "points": []}

    record: dict[str, Any] = {
        "task_id": task_id,
        "schema_version": "harness-gold-override/1.0.0",
        "base_date": base_date,
        "source": "independent_gildata_mcp",
        "reads_tested_answers": False,
        "calls": [],
        "points": [],
        "missing": [],
    }
    for spec in plan:
        template = spec["query"]
        candidates = (_date_candidates(base_date) if spec.get("date_pinned")
                      else [base_date])
        query = template.replace("{d}", candidates[0])
        if dry_run:
            record["calls"].append({"tool": spec["tool"], "arguments": {"query": query},
                                    "ok": None, "sha256": None})
            continue
        result = {"ok": False, "text": "", "error": "未取数"}
        data_date = candidates[0]
        for candidate in candidates:
            query = template.replace("{d}", candidate)
            data_date = candidate
            result = mcp_call(spec["tool"], {"query": query})
            # 只有 ``date_pinned`` 的题目才要求返回里出现该日期；其余题目（公告、
            # 财报、分红）本来就不会把查询日原样回显，不能拿这条判据去筛。
            if not spec.get("date_pinned") or candidate in result["text"]:
                break
        record["calls"].append({
            "tool": spec["tool"],
            "arguments": {"query": query},
            "data_date": data_date,
            "ok": result["ok"],
            "error": result["error"],
            "sha256": _sha256(result["text"]) if result["ok"] else None,
            "chars": len(result["text"]),
        })
        if result["ok"]:
            # 原始返回**完整留存**。截断是本模块第一版的直接错误来源：
            # ``_extract_points`` 只留 4000 字符，LEG-027 的 500 行明细只剩前
            # 约 40 行，Codex 报的分市场汇总（沪 468 / 深 355 / 北 63）落在
            # 被切掉的部分里，于是**答对的被判 19%**。策展人要看得见全表。
            record.setdefault("raw_text", []).append({
                "tool": spec["tool"],
                "text": result["text"],
            })
        if not result["ok"]:
            record["missing"].append(
                f"{spec['tool']} 取数未成功：{result['error']}；相应要点无法核验")
            continue
        points = _extract_points(spec["tool"], result["text"])
        if spec.get("date_pinned"):
            # 同一次返回里可能既有「10-27 日行情」又有「今天的实时行情」。
            # 只保留带目标交易日的表，否则今天的价格会混进 Gold，把旧答案
            # 里今天恰好出现过的数字算成命中。
            dated = [point for point in points if data_date in point]
            if dated:
                points = dated
        record["points"].extend(points)

    record["status"] = "ok" if record["points"] else "no_points"
    return record


def _extract_points(tool: str, text: str) -> list[str]:
    """从 MCP 返回里抽出**可逐字核对**的要点。

    只做结构化的浅解析：MCP 大多把结果塞在 ``{"code":0,"results":[...]}`` 里，
    取每个 result 的 ``table_markdown``。不做语义归纳——那是人的活，
    这里只负责把「取到了什么」如实记下来，供 ``gold_adapter`` 做逐字对照。

    **不截断**。第一版在这里切了 4000 字符，实测立刻出问题：LEG-027 的
    500 行明细只剩前约 40 行，而回答报的是分市场汇总，落在被切掉的区间里，
    于是**答对的被判 19%**。策展与核对都要看全表，截断只省磁盘、不省事。

    解析不出结构化载荷时**原样保留**：宁可给一段可搜索的原文，
    也不要因为解析失败把事实丢掉。
    """
    points: list[str] = []
    stripped = text.strip()
    try:
        payload = json.loads(stripped)
    except (ValueError, TypeError):
        return [stripped] if stripped else []

    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list):
        return [stripped] if stripped else []
    for item in results:
        if not isinstance(item, dict):
            continue
        api = str(item.get("api_name") or tool)
        table = item.get("table_markdown")
        if isinstance(table, str) and table.strip():
            points.append(f"[{api}] " + table.strip())
        elif table is not None:
            points.append(f"[{api}] " + json.dumps(item, ensure_ascii=False))
    return points or ([stripped] if stripped else [])


def base_date_of(run_dir: Path) -> str:
    """本批的基准日——取 ``batch_report.json`` / runlog 里的 ``batch_as_of``。

    用**批次时点**而不是「今天」：重取出来的 Gold 必须绑定这一批，
    否则下次再跑又会不同期。

    首次跑 ``all`` 时 ``eval_results.json`` 还不存在、``batch_report.json`` 也
    不记批次时点，所以再加一条兜底：批次目录名由 ``make_layout`` 按
    ``YYYYMMDD-HHMMSS`` 生成，日期部分就是批次启动日。
    """
    for rel in ("01_traces/batch_report.json",):
        path = run_dir / rel
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (ValueError, TypeError):
                continue
            stamp = str(data.get("batch_as_of") or "")
            if len(stamp) >= 10:
                return stamp[:10]
    payload = run_dir / "05_evaluation/eval_results.json"
    if payload.is_file():
        try:
            data = json.loads(payload.read_text(encoding="utf-8"))
            stamp = str(data.get("batch_as_of") or "")
            if len(stamp) >= 10:
                return stamp[:10]
        except (ValueError, TypeError):
            pass
    # ``eval_out/20261027-190625 copy`` 这类目录名同样按前缀取到 2026-10-27。
    m = re.search(r"(20\d{2})(\d{2})(\d{2})-\d{6}", run_dir.name)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    raise SystemExit(f"取不到批次时点：{run_dir} 里没有可用的 batch_as_of")


def out_dir_of(run_dir: Path) -> Path:
    return run_dir / "03_compiled_assets" / "gold_override"


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="按当批时点重拓动态 Gold")
    parser.add_argument("--run-dir", required=True, help="批次目录")
    parser.add_argument("--only", default="", help="只重取这些题，逗号分隔（默认全部）")
    parser.add_argument("--base-date", default="", help="覆盖基准日 YYYY-MM-DD（默认取批次时点）")
    parser.add_argument("--dry-run", action="store_true", help="只打印取数计划，不联网")
    args = parser.parse_args(argv)

    run_dir = Path(args.run_dir)
    if not run_dir.is_dir():
        raise SystemExit(f"--run-dir 不存在：{run_dir}")
    base_date = args.base_date or base_date_of(run_dir)
    wanted = [t.strip() for t in args.only.split(",") if t.strip()] or sorted(RETRIEVAL_PLAN)

    print(f"=== 重拓动态 Gold ===\n  批次：{run_dir}\n  基准日：{base_date}")
    print(f"  题目：{len(wanted)} 道\n")

    out_dir = out_dir_of(run_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for task_id in wanted:
        record = rebuild_task(task_id, base_date, dry_run=args.dry_run)
        if args.dry_run:
            calls = record.get("calls") or []
            print(f"  {task_id:<10} 计划 {len(calls)} 次取数")
            for c in calls:
                print(f"      {c['tool']:<24} {c['arguments']['query'][:70]}")
            continue
        path = out_dir / f"{task_id}.json"
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
        written.append(path)
        ok = sum(1 for c in record["calls"] if c.get("ok"))
        print(f"  {task_id:<10} {record['status']:<10} 取数 {ok}/{len(record['calls'])} 成功，"
              f"要点 {len(record['points'])} 条，缺口 {len(record['missing'])} 项")
        for m in record["missing"]:
            print(f"      ⚠ {m[:100]}")

    if written:
        print(f"\n  写入 {len(written)} 份 -> {out_dir}")
        print("  下一步：重跑 eval，适配器会自动加载 override（见 gold_adapter.load_override）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
