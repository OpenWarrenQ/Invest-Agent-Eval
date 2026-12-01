"""Token and cost accounting for the evaluation side (judges and dynamic Gold).

The harness side already has its own price table and ``RunMetrics.cost_cny``.
This module deliberately does **not** touch that table: judge and Gold models are
priced in different currencies (USD for Claude, CNY for Qwen), so mixing them
into one "total CNY" number would require an invented FX rate.

What is counted
---------------
* Harness batch: ``RunMetrics`` of every evaluated run (input / cached / output
  tokens plus ``cost_cny``), including sub-agent usage as priced by ``estimate_cost``.
* Layer 1A: every ``JudgeOutput.usage`` saved in ``eval_results.json``.
* Layer 1B: every comparison judge ``usage`` saved in the Layer 1B payload.
* Dynamic Gold: token columns of the Claude trace workbook.

The report shows one ledger with three buckets (harness / judges / gold) and,
because judge and Gold prices are USD while the harness table is CNY, a
separately-labelled converted total.  The authoritative numbers are the
per-currency ones; the conversion uses ``config.USD_TO_CNY_RATE`` and the rate
actually used is written into the payload.

What is not counted
-------------------
* startup probes and the JSON round-trip in ``selftest``;
* runner-internal retries whose events were archived before the final shard;
* tool/data-vendor fees and infrastructure.

When a model has no cache-hit price, cached tokens are charged at the input
price and the assumption is recorded in ``notes`` rather than silently dropped.
"""
from __future__ import annotations

import copy
import re
from datetime import datetime
from typing import Any, Iterable, Mapping, Sequence

from eval_suite.core import config
from eval_suite.ingest.runlog import fresh_and_cached


def _num(value: Any) -> float:
    try:
        if value is None or value == "":
            return 0.0
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _norm(value: str) -> str:
    return re.sub(r"[\s_\-.]", "", str(value or "")).lower()


def normalize_usage(raw: Mapping[str, Any] | None) -> dict[str, float]:
    """Normalise both OpenAI-style and runner-style usage dictionaries.

    ``input_tokens`` is the **fresh** input count; ``cached_tokens`` is kept
    separate so a cache-hit price can be applied when one is known.
    """
    raw = raw or {}
    prompt = _num(raw.get("prompt_tokens") or raw.get("input_tokens"))
    details = raw.get("prompt_tokens_details") or {}
    cached = _num(
        details.get("cached_tokens")
        or raw.get("cached_tokens")
        or raw.get("prompt_cache_hit_tokens")
        or raw.get("cache_read_input_tokens")
    )
    output = _num(raw.get("completion_tokens") or raw.get("output_tokens"))
    total = _num(raw.get("total_tokens"))
    fresh = max(0.0, prompt - cached) if cached else prompt
    if total <= 0:
        total = fresh + cached + output
    return {
        "input_tokens": fresh,
        "cached_tokens": cached,
        "output_tokens": output,
        "total_tokens": total,
    }


def usage_from_trace_row(row: Any) -> dict[str, float]:
    """Usage from a :class:`eval_suite.ingest.runlog.TraceRow`.

    Claude reports net input separately from cache reads/writes, so no
    subtraction is performed here.
    """
    fresh = _num(getattr(row, "input_tokens", None))
    cached = _num(getattr(row, "cached_read_tokens", None)) + _num(
        getattr(row, "cached_write_tokens", None)
    )
    output = _num(getattr(row, "output_tokens", None))
    total = _num(getattr(row, "total_tokens", None))
    if total <= 0:
        total = fresh + cached + output
    return {
        "input_tokens": fresh,
        "cached_tokens": cached,
        "output_tokens": output,
        "total_tokens": total,
    }


def add_usage(target: dict[str, float], usage: Mapping[str, Any]) -> None:
    for key in ("input_tokens", "cached_tokens", "output_tokens", "total_tokens"):
        target[key] = float(target.get(key) or 0.0) + float(usage.get(key) or 0.0)


def blank_usage() -> dict[str, float]:
    return {
        "input_tokens": 0.0,
        "cached_tokens": 0.0,
        "output_tokens": 0.0,
        "total_tokens": 0.0,
    }


def _rate(value: Any) -> float:
    """展示用汇率；非法值退回 config。"""
    try:
        rate = float(value)
    except (TypeError, ValueError):
        return float(config.USD_TO_CNY_RATE)
    return rate if rate > 0 else float(config.USD_TO_CNY_RATE)


def _metric(obj: Any, name: str, default: Any = None) -> Any:
    """Read a field from a dataclass (``RunMetrics``) or a plain mapping."""
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


#: 一侧会话（父或子）的 token 口径。
_SIDE_TOKEN_KEYS = ("input_raw", "cached", "fresh", "output", "total_raw", "billable")
#: 一侧会话的钱：三档 + 小计。与 token 放同一行，读者才能一行看完「多少量、多少钱」。
_SIDE_COST_KEYS = ("cost_fresh", "cost_cached", "cost_output", "cost")
_LEDGER_SIDE_KEYS = _SIDE_TOKEN_KEYS + _SIDE_COST_KEYS


def _blank_side() -> dict[str, float]:
    return {key: 0.0 for key in _LEDGER_SIDE_KEYS}


def _round_side(side: Mapping[str, Any]) -> dict[str, float]:
    out = {key: round(_num(side.get(key)), 3) for key in _SIDE_TOKEN_KEYS}
    out.update({key: round(_num(side.get(key)), 6) for key in _SIDE_COST_KEYS})
    return out


def _add_side(target: dict[str, float], side: Mapping[str, Any]) -> None:
    for key in _LEDGER_SIDE_KEYS:
        target[key] = _num(target.get(key)) + _num(side.get(key))


def _side(raw: float, cached_read: float, output: float, total: float,
          billable: float) -> dict[str, float]:
    """一侧会话（父或子）的 token 五件套 + 可计费量。"""
    fresh, cached = fresh_and_cached(raw, cached_read)
    return {
        "input_raw": raw,
        "cached": cached,
        "fresh": fresh,
        "output": output,
        "total_raw": total or (fresh + cached + output),
        "billable": billable or (fresh + output),
    }


def _harness_price(model: str) -> tuple[str, Mapping[str, Any]]:
    """跑批侧单价行：``(命中的表键, 价目)``；只有兜底行命中时键为空串。"""
    row = config.price_for(model)
    if row is None:
        return "", dict(config.HARNESS_PRICE_FALLBACK)
    key = next((k for k, v in config.HARNESS_MODEL_PRICES.items() if v == row), "")
    return key, row


def _side_cost_parts(side: Mapping[str, Any], row: Mapping[str, Any]) -> dict[str, float]:
    """一侧会话的三档金额与小计（元）。公式与 ``metrics.estimate_cost`` 同源。"""
    cached_rate = row.get("input_cached", row.get("cached_input", row.get("input")))
    fresh = _num(side.get("fresh")) * _num(row.get("input")) / 1_000_000.0
    cached = _num(side.get("cached")) * _num(cached_rate) / 1_000_000.0
    output = _num(side.get("output")) * _num(row.get("output")) / 1_000_000.0
    return {"cost_fresh": fresh, "cost_cached": cached, "cost_output": output,
            "cost": fresh + cached + output}


def _side_cost(side: Mapping[str, Any], row: Mapping[str, Any]) -> float:
    return _side_cost_parts(side, row)["cost"]


def _add_side_money(target: dict[str, float], side: Mapping[str, Any],
                    row: Mapping[str, Any]) -> None:
    for key, value in _side_cost_parts(side, row).items():
        target[key] = _num(target.get(key)) + value


def _side_formula(side: Mapping[str, Any], row: Mapping[str, Any]) -> str:
    """把代入后的算式写成一行字，供报告留痕：数字对不对，读者可以自己按一遍。"""
    cached_rate = row.get("input_cached", row.get("cached_input", row.get("input")))

    def _fmt(value: Any) -> str:
        return f"{_num(value):g}"

    return (
        f"{_num(side.get('fresh')):,.0f}×{_fmt(row.get('input'))}"
        f" + {_num(side.get('cached')):,.0f}×{_fmt(cached_rate)}"
        f" + {_num(side.get('output')):,.0f}×{_fmt(row.get('output'))}"
        f" = {_side_cost(side, row):.4f}"
    )


def harness_ledger(records: Sequence[Any]) -> dict[str, Any]:
    """跑批侧（三个被测平台）的 Token 与成本总账，父会话与子 Agent 分列。

    为什么是**一本共用的账**：成本是派生量（token × 价目）。HTML 与 Excel 各写
    一遍乘法，改价只改一处、两份产物立刻对不上，而读者只会看到「同一批东西两个
    数」。这里只在源头算一次，两边都读它，并额外给出三重留痕：

    * ``price_key``：这一行是按哪条单价算的（走兜底行会写明）；
    * ``formula``：代入实际数字的算式，读者可以手算复核；
    * ``cost_delta``：本账重算值 − 该平台各 run 记录在案的 ``cost_cny``
      （由 ``metrics.estimate_cost`` 独立算出）。两套实现互相校验，差异非零说明
      有人只改了一边，**不要当成四舍五入忽略**。

    口径与 ``metrics.estimate_cost`` 逐项同源：
    ``fresh``/``cached`` 走 ``runlog.fresh_and_cached``，且缓存只认
    ``cached_read_tokens``（缓存写入量不计费）；``billable`` = fresh + output，
    父、子各算一次再相加。单价按**实跑模型**匹配（``telemetry.model``，取不到时
    退回配置里的被测平台钉模型），匹配不上用 ``[pricing.harness.default]``。
    """
    platforms: dict[str, dict[str, Any]] = {}
    for record in records or ():
        metrics = getattr(record, "metrics", None)
        if metrics is None:
            continue
        runlog = getattr(record, "runlog", None) or {}
        telemetry = runlog.get("telemetry") or {}
        child_block = (runlog.get("agents") or {}).get("tokens") or {}
        harness = str(_metric(metrics, "harness") or getattr(record, "harness", "") or "未标注")
        entry = platforms.setdefault(harness, {
            "harness": harness,
            "runs": 0,
            "failed_runs": 0,
            "priced_runs": 0,
            "unpriced_runs": 0,
            "parent": _blank_side(),
            "child": _blank_side(),
            "cost": 0.0,
            "recorded_cost": 0.0,
            "models": set(),
            "price_keys": set(),
            "parts": {},
        })
        model = (
            str(telemetry.get("model") or "").strip()
            or str(_metric(metrics, "cost_model") or "").strip()
            or str(config.HARNESS_DEFAULT_MODEL.get(harness, ""))
        )
        key, row = _harness_price(model)
        entry["models"].add(model or "未标注")
        entry["price_keys"].add(key or "默认兜底行（[pricing.harness.default]）")

        parent = _side(
            _num(telemetry.get("input_tokens")),
            _num(telemetry.get("cached_read_tokens")),
            _num(telemetry.get("output_tokens")),
            _num(telemetry.get("total_tokens")),
            _num(_metric(metrics, "billable_tokens_parent")),
        )
        child = _side(
            _num(child_block.get("input")),
            _num(child_block.get("cached_read")),
            _num(child_block.get("output")),
            _num(child_block.get("total")),
            _num(_metric(metrics, "billable_tokens_subagent")),
        )
        if child["total_raw"] <= 0:
            # 子 Agent 明细没回报原始总量时，退回 metrics 里的合计（口径同前）。
            child["total_raw"] = _num(_metric(metrics, "subagent_tokens"))

        entry["runs"] += 1
        if not bool(_metric(metrics, "ok", False)):
            entry["failed_runs"] += 1
        _add_side(entry["parent"], parent)
        _add_side(entry["child"], child)
        _add_side_money(entry["parent"], parent, row)
        _add_side_money(entry["child"], child, row)
        # 按「命中的单价行」分桶：同一平台换了模型（或换了价目表）时，算式要能
        # 逐行给出，而不是拿最后一次的单价去解释全部 token——那会算出一个和
        # 明细对不上的金额，正是本账要消灭的那种数。
        part = entry["parts"].setdefault(key, {
            "key": key, "row": row, "parent": _blank_side(),
            "child": _blank_side(), "cost": 0.0,
        })
        _add_side(part["parent"], parent)
        _add_side(part["child"], child)
        part["cost"] += _side_cost(parent, row) + _side_cost(child, row)
        entry["recorded_cost"] += _num(_metric(metrics, "cost_cny"))
        if bool(_metric(metrics, "cost_priced", False)):
            entry["priced_runs"] += 1
        else:
            entry["unpriced_runs"] += 1
    rows: list[dict[str, Any]] = []
    totals_parent = _blank_side()
    totals_child = _blank_side()
    totals: dict[str, Any] = {
        "runs": 0, "failed_runs": 0, "priced_runs": 0, "unpriced_runs": 0,
        "cost": 0.0, "recorded_cost": 0.0,
    }
    for entry in sorted(platforms.values(), key=lambda item: item["harness"]):
        parts = entry.pop("parts")
        entry["parent"] = _round_side(entry["parent"])
        entry["child"] = _round_side(entry["child"])
        entry["model"] = "、".join(sorted(entry["models"])) or "未标注"
        entry["price_key"] = "、".join(sorted(entry["price_keys"]))
        entry.pop("models", None)
        entry.pop("price_keys", None)
        entry["cost"] = round(
            _num(entry["parent"]["cost"]) + _num(entry["child"]["cost"]), 6)
        entry["recorded_cost"] = round(entry["recorded_cost"], 6)
        entry["cost_delta"] = round(entry["cost"] - entry["recorded_cost"], 6)
        entry["currency"] = "CNY"
        formula_parts = []
        for part in parts.values():
            label = part["key"] or "默认兜底行（[pricing.harness.default]）"
            formula_parts.append(
                f"〔{label}〕父 {_side_formula(part['parent'], part['row'])}；"
                f"子 {_side_formula(part['child'], part['row'])}"
            )
        entry["formula"] = "；".join(formula_parts)
        first = next(iter(parts.values()), None)
        price_row = (first or {}).get("row") or config.HARNESS_PRICE_FALLBACK
        entry["price_input"] = _num(price_row.get("input"))
        entry["price_cached"] = _num(
            price_row.get("input_cached", price_row.get("cached_input", price_row.get("input"))))
        entry["price_output"] = _num(price_row.get("output"))
        rows.append(entry)
        _add_side(totals_parent, entry["parent"])
        _add_side(totals_child, entry["child"])
        totals["runs"] += int(entry["runs"])
        totals["failed_runs"] += int(entry["failed_runs"])
        totals["priced_runs"] += int(entry["priced_runs"])
        totals["unpriced_runs"] += int(entry["unpriced_runs"])
        totals["cost"] += float(entry["cost"])
        totals["recorded_cost"] += float(entry["recorded_cost"])

    totals["cost"] = round(totals["cost"], 6)
    totals["recorded_cost"] = round(totals["recorded_cost"], 6)
    totals["cost_delta"] = round(totals["cost"] - totals["recorded_cost"], 6)
    totals["parent"] = _round_side(totals_parent)
    totals["child"] = _round_side(totals_child)
    totals["billable"] = round(totals["parent"]["billable"] + totals["child"]["billable"], 3)
    totals["total_raw"] = round(totals["parent"]["total_raw"] + totals["child"]["total_raw"], 3)
    return {
        "platforms": rows,
        "totals": totals,
        "currency": "CNY",
        "pricing": dict(config.HARNESS_PRICE_FALLBACK),
        "model_prices": {k: dict(v) for k, v in config.HARNESS_MODEL_PRICES.items()},
    }


def collect_harness(records: Sequence[Any]) -> dict[str, Any]:
    """跑批侧用量摘要 = :func:`harness_ledger` 的扁平视图。

    报告与 Excel 都从这一份取数，所以「成本页的合计」与「成本总账的明细」不可能
    各算各的。``tokens`` 给的是**父会话**口径（成本页的 chip 与总账表头都这么标），
    子 Agent 的量单列在 ``subagent_tokens`` 与 ``child`` 里。
    """
    ledger = harness_ledger(records)
    totals = ledger["totals"]
    platforms = []
    for row in ledger["platforms"]:
        platforms.append({
            "harness": row["harness"],
            "model": row["model"],
            "price_key": row["price_key"],
            "runs": row["runs"],
            "failed_runs": row["failed_runs"],
            "priced_runs": row["priced_runs"],
            "unpriced_runs": row["unpriced_runs"],
            "tokens": {
                "input_tokens": row["parent"]["fresh"],
                "cached_tokens": row["parent"]["cached"],
                "output_tokens": row["parent"]["output"],
                "total_tokens": row["parent"]["total_raw"],
            },
            "subagent_tokens": row["child"]["total_raw"],
            "parent": row["parent"],
            "child": row["child"],
            "cost": {"CNY": row["cost"]} if row["cost"] else {},
            "cost_cny": row["cost"],
            "recorded_cost": row["recorded_cost"],
            "cost_delta": row["cost_delta"],
            "formula": row["formula"],
        })
    parent_tokens = {
        "input_tokens": totals["parent"]["fresh"],
        "cached_tokens": totals["parent"]["cached"],
        "output_tokens": totals["parent"]["output"],
        "total_tokens": totals["parent"]["total_raw"],
    }
    return {
        "runs": totals["runs"],
        "failed_runs": totals["failed_runs"],
        "priced_runs": totals["priced_runs"],
        "unpriced_runs": totals["unpriced_runs"],
        "tokens": {k: round(float(v), 3) for k, v in parent_tokens.items()},
        "subagent_tokens": totals["child"]["total_raw"],
        "billable": totals["billable"],
        "parent": totals["parent"],
        "child": totals["child"],
        "cost": {"CNY": totals["cost"]} if totals["cost"] else {},
        "cost_cny": totals["cost"],
        "recorded_cost": totals["recorded_cost"],
        "cost_delta": totals["cost_delta"],
        "platforms": platforms,
        "ledger": ledger,
        "pricing": dict(config.HARNESS_PRICE_FALLBACK),
        "currency": "CNY",
    }


def price_for(model: str) -> tuple[str, Mapping[str, Any]] | None:
    """Return ``(matched_key, price_row)`` for a model name, if priced.

    匹配顺序：**先全等，再取最长的包含匹配**。原来是「谁先命中算谁的」，于是
    ``deepseek-v4-1-flash-260910`` 这种带日期后缀的回报可能被一条更短、更模糊的
    键先截走；最长的键才是信息量最大的那一条（``deepseek-v4.1-flash`` 比
    ``flash`` 更贴近事实）。匹配不上返回 ``None``，由调用方决定是退回兜底价还是
    标注「未匹配价格」——这里不替它猜。
    """
    wanted = _norm(model)
    if not wanted:
        return None
    hits: list[tuple[int, str, Mapping[str, Any]]] = []
    for key, row in config.EVAL_MODEL_PRICES.items():
        norm = _norm(key)
        if norm == wanted:
            return key, row
        if norm and (norm in wanted or wanted in norm):
            hits.append((len(norm), key, row))
    if not hits:
        return None
    hits.sort(key=lambda item: item[0], reverse=True)
    return hits[0][1], hits[0][2]


def _add_cost(target: dict[str, float], currency: str, amount: float) -> None:
    if amount:
        target[currency] = round(float(target.get(currency) or 0.0) + float(amount), 6)


def _cost_for(usage: Mapping[str, Any], price: Mapping[str, Any]) -> tuple[float, bool]:
    """Return ``(cost, cached_price_was_assumed)`` in the price row's currency."""
    input_price = _num(price.get("input"))
    output_price = _num(price.get("output"))
    cached_price = price.get("cached_input")
    assumed = cached_price is None
    if assumed:
        cached_price = input_price
    amount = (
        _num(usage.get("input_tokens")) * input_price
        + _num(usage.get("cached_tokens")) * _num(cached_price)
        + _num(usage.get("output_tokens")) * output_price
    ) / 1_000_000.0
    return amount, assumed


def usage_cost_components(usage: Mapping[str, Any], model: str) -> dict[str, Any] | None:
    """一个规范 usage 块（评委 / 动态 Gold）按模型单价算出的三档费用与小计。

    ``normalize_usage`` 已经把未命中缓存的部分放进 ``input_tokens``、命中量放进
    ``cached_tokens``，所以评测侧没有跑批侧那种「gross / net 两种口径」的歧义，
    不需要再拆一次。返回的 ``price_key`` 与 ``assumed`` 是留痕：这一笔按哪条价目
    算的、缓存价是不是缺项退回输入价了。价格匹配不上返回 ``None``——宁可让调用方
    写「未匹配价格」，也不要给一个看起来像算出来的金额。
    """
    found = price_for(model)
    if not found:
        return None
    key, price = found
    input_price = _num(price.get("input"))
    output_price = _num(price.get("output"))
    cached_price = price.get("cached_input")
    assumed = cached_price is None
    if assumed:
        cached_price = input_price
    fresh = _num(usage.get("input_tokens"))
    cached = _num(usage.get("cached_tokens"))
    output = _num(usage.get("output_tokens"))
    fresh_cost = fresh * input_price / 1_000_000.0
    cached_cost = cached * _num(cached_price) / 1_000_000.0
    output_cost = output * output_price / 1_000_000.0
    return {
        "model": model,
        "price_key": key,
        "currency": str(price.get("currency") or ""),
        "input_price": input_price,
        "cached_price": _num(cached_price),
        "output_price": output_price,
        "assumed": assumed,
        "fresh": fresh,
        "cached": cached,
        "output": output,
        "billable": fresh + output,
        "fresh_cost": fresh_cost,
        "cached_cost": cached_cost,
        "output_cost": output_cost,
        "total": fresh_cost + cached_cost + output_cost,
    }


def _entry(jid: str) -> dict[str, Any]:
    return {
        "judge_id": jid,
        "models": set(),
        "calls": 0,
        "ok_calls": 0,
        "failed_calls": 0,
        "unpriced_calls": 0,
        "tokens": blank_usage(),
        "cost": {},
        "cache_price_assumed": False,
    }


def _finish_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "judge_id": entry.get("judge_id") or "",
        "model": "、".join(sorted(entry.get("models") or [])) or "未标注",
        "calls": int(entry.get("calls") or 0),
        "ok_calls": int(entry.get("ok_calls") or 0),
        "failed_calls": int(entry.get("failed_calls") or 0),
        "unpriced_calls": int(entry.get("unpriced_calls") or 0),
        "tokens": dict(entry.get("tokens") or blank_usage()),
        "cost": {k: round(float(v), 6) for k, v in (entry.get("cost") or {}).items()},
        "cache_price_assumed": bool(entry.get("cache_price_assumed")),
    }


def _add_judge(
    judges: dict[str, dict[str, Any]],
    layers: dict[str, dict[str, Any]],
    *,
    phase: str,
    judge_id: str,
    model: str,
    usage: Mapping[str, Any],
    ok: bool,
) -> None:
    entry = judges.setdefault(judge_id or "?", _entry(judge_id or "?"))
    entry["models"].add(model or "未标注")
    entry["calls"] += 1
    entry["ok_calls" if ok else "failed_calls"] += 1
    add_usage(entry["tokens"], usage)

    layer = layers.setdefault(phase, {"tokens": blank_usage(), "cost": {}})
    add_usage(layer["tokens"], usage)

    price = price_for(model)
    if not price:
        entry["unpriced_calls"] += 1
        return
    _, row = price
    amount, assumed = _cost_for(usage, row)
    currency = str(row.get("currency") or "")
    _add_cost(entry["cost"], currency, amount)
    _add_cost(layer["cost"], currency, amount)
    entry["cache_price_assumed"] = entry["cache_price_assumed"] or assumed


def _sum_costs(buckets: Iterable[Mapping[str, float]]) -> dict[str, float]:
    out: dict[str, float] = {}
    for bucket in buckets:
        for currency, amount in (bucket or {}).items():
            _add_cost(out, currency, amount)
    return out


def _totals(
    judge_list: Sequence[Mapping[str, Any]],
    gold: Mapping[str, Any],
    harness: Mapping[str, Any] | None = None,
    usd_cny: float | None = None,
) -> dict[str, dict[str, float]]:
    """按币种汇总；跨币种只在额外的一行 ``grand_cny`` 里折算。"""
    totals: dict[str, dict[str, float]] = {}
    judged = _sum_costs([entry.get("cost") or {} for entry in judge_list])
    if judged:
        totals["judges"] = judged
    gold_cost = dict(gold.get("cost") or {})
    if gold_cost:
        totals["gold"] = gold_cost
    evaluation = _sum_costs([judged, gold_cost])
    if evaluation:
        totals["evaluation"] = evaluation
        # 旧键名，保留给仍读 ``combined`` 的下游（xlsx/脚本）。
        totals["combined"] = dict(evaluation)
    harness_cost = dict((harness or {}).get("cost") or {})
    if harness_cost:
        totals["harness"] = harness_cost
    grand = _sum_costs([harness_cost, evaluation])
    if grand:
        totals["grand"] = grand
        rate = _rate(usd_cny)
        cny = float(grand.get("CNY") or 0.0) + float(grand.get("USD") or 0.0) * rate
        totals["grand_cny"] = {"CNY": round(cny, 6)}
    return totals


def price_gold(gold: Mapping[str, Any]) -> dict[str, Any]:
    """用冻结的 token 重算动态 Gold 的成本，补上没有定价的那一段。

    为什么需要重算：``collect_usage`` 在采集时就给 Gold 定价，但**价目表是后长
    出来的**——早期批次跑完时表里还不认识网关实际回报的后端模型（本批就是
    ``deepseek-v4-1-flash-260910``），于是 ``cost`` 落成 ``{}``、
    ``unpriced_runs`` 记成 29。重算只需要冻结的 token 数，和跑批侧的
    ``_frozen_cost`` 是同一个思路：**不重跑、不重调评委**，只把价目表补齐。

    触发条件是「有未定价的运行」而不只是「cost 为空」——只认空值会让**部分定价**
    的批次永远停在半价状态（一半 run 有价、一半没价，合计看着像个数其实少一半）。
    重算过的包会写上 ``repriced`` 与 ``price_key``，报告据此注明「金额是按当前
    价目补算的」。
    """
    out = copy.deepcopy(dict(gold))
    tokens = out.get("tokens") or {}
    if not float(tokens.get("total_tokens") or 0):
        return out
    if out.get("cost") and not int(out.get("unpriced_runs") or 0):
        return out
    models = [part for part in str(out.get("model") or "").split("、") if part.strip()]
    for candidate in [*models, config.GOLD_MODEL_PIN]:
        price = price_for(candidate)
        if not price:
            continue
        key, row = price
        amount, assumed = _cost_for(tokens, row)
        currency = str(row.get("currency") or "")
        out["cost"] = {}
        _add_cost(out["cost"], currency, amount)
        out["model_costs"] = {candidate: {currency: round(amount, 6)}}
        out["price_keys"] = [key]
        out["cache_price_assumed"] = bool(out.get("cache_price_assumed")) or assumed
        out["unpriced_runs"] = 0
        out["priced_runs"] = int(out.get("runs") or 0)
        out["repriced"] = True
        out["repriced_with"] = key
        # 算式留痕：读者可以拿 token 数与价目表自己复核这一行。
        out["formula"] = (
            f"{_num(tokens.get('input_tokens')):,.0f}×{_num(row.get('input')):g}"
            f" + {_num(tokens.get('cached_tokens')):,.0f}×"
            f"{_num(row.get('cached_input', row.get('input'))):g}"
            f" + {_num(tokens.get('output_tokens')):,.0f}×{_num(row.get('output')):g}"
            f" = {amount:.4f} {currency}"
        )
        break
    return out


def totals_for(
    judge_list: Sequence[Mapping[str, Any]],
    gold: Mapping[str, Any],
    harness: Mapping[str, Any] | None = None,
    usd_cny: float | None = None,
) -> dict[str, dict[str, float]]:
    """Public wrapper used by the report when it re-renders an old payload."""
    return _totals(judge_list, gold, harness, usd_cny)


def _notes(
    judge_list: Sequence[Mapping[str, Any]],
    gold: Mapping[str, Any],
    harness: Mapping[str, Any] | None = None,
    usd_cny: float | None = None,
) -> list[str]:
    notes: list[str] = []
    harness = harness or {}
    if any(e.get("cache_price_assumed") for e in judge_list) or gold.get("cache_price_assumed"):
        notes.append("未提供缓存命中价的模型，缓存 token 暂按输入价估算；该假设已在成本页标注。")
    notes.append("成本只按 token 单价估算，不含工具调用、数据供应商、网络和机器成本。")
    notes.append(
        "跑批侧成本来自各平台 trace 的 token 与统一价目（输入 2 元、缓存 0.04 元、"
        "输出 8 元 / 百万 tokens）；子 Agent 的用量按父模型单价计入，因此包含并行扇出的花费。"
    )
    notes.append(
        "成本不是采集量，是算出来的：报告与 Excel 的每一个金额都能复算——"
        "fresh × 输入价 + 缓存命中 × 缓存价 + 输出 × 输出价（单位元/百万 token）。"
        "成本总账逐平台给出「记录成本」（各 run 的 cost_cny 之和，由独立的计价函数"
        "metrics.estimate_cost 算出）与「差异」两列：两套实现互相校验，差异为 0 "
        "说明算法一致；差异非零就是有人只改了其中一边，必须查清再解读金额。"
    )
    notes.append("跑批 Token 列是父进程计数，子 Agent 的合计单列；两者相加才是全部消耗的 token。")
    notes.append("评委 token 来自已落盘的 Judge usage；比较层（Layer 1B）单独计入，不重复计绝对分调用。")
    notes.append("命中 Judge 缓存时，usage 是首次调用时的用量重放，不代表本次又产生了一笔账单；缓存命中率请另看 Judge 缓存摘要。")
    notes.append(
        f"Gold token 来自合并后的 {gold.get('harness') or 'Gold 生成者'} trace；"
        "runner 内部被作废的重试事件不计入。")
    notes.append("Gold 记的是 Gold 生成者整跑的用量；即使本批最终优先采用独立重拓 Gold，这一跑的花费仍计入。")
    if harness.get("cost"):
        notes.append(
            f"跑批侧有 {int(harness.get('unpriced_runs') or 0)} 条运行未匹配到单价，"
            "其 token 已计入、成本未计入；需检查配置文件里的被测平台钉模型与 [pricing] 单价表。"
        )
    rate = _rate(usd_cny)
    notes.append(
        f"跨币种合计按 1 USD = {rate:g} CNY 折算，只用于给出总量级；"
        "权威口径是分币种金额，汇率可用 --usd-cny 覆盖。"
    )
    if any(e.get("unpriced_calls") for e in judge_list) or gold.get("unpriced_runs"):
        notes.append(
            "有调用未匹配到价格表，相关 token 已记录但成本为空；"
            "需在配置文件的 [pricing.judge] 里补上该模型的单价。"
        )
    return notes


def notes_for(
    judge_list: Sequence[Mapping[str, Any]],
    gold: Mapping[str, Any],
    harness: Mapping[str, Any] | None = None,
    usd_cny: float | None = None,
) -> list[str]:
    """公开入口：按**当前**口径重新生成成本说明。

    报告不再直接印冻结包里的 ``notes``——旧批次的那几句是当时写的，措辞会对不上
    现在页面上画的表（例如旧文字写「未匹配价格」而页面已按新价目补算过）。说明与
    数字必须来自同一版逻辑，否则读者又会看到「文字和表格对不上」。
    """
    return _notes(judge_list, gold, harness, usd_cny)


def merge_comparison(
    payload: Mapping[str, Any],
    comparison_payload: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """把 Layer 1B 的比较调用并入已有的成本包。

    ``pipeline.evaluate`` 只跑 Layer 1A；Layer 1B 在 ``cmd_all`` 里随后执行，
    那时 Gold 的 trace 已经不需要再读一遍，所以这里从已落盘的统计包续算，
    而不是重新收集。重复调用是幂等的**前提**是不重复叠加：合并只跑一次，
    调用方应在 comparison 结束后立刻调用。
    """
    out = copy.deepcopy(dict(payload))
    if not comparison_payload:
        return out

    judges: dict[str, dict[str, Any]] = {}
    for item in out.get("judges") or []:
        jid = str(item.get("judge_id") or "?")
        entry = _entry(jid)
        entry.update({
            "calls": int(item.get("calls") or 0),
            "ok_calls": int(item.get("ok_calls") or 0),
            "failed_calls": int(item.get("failed_calls") or 0),
            "unpriced_calls": int(item.get("unpriced_calls") or 0),
            "tokens": dict(item.get("tokens") or blank_usage()),
            "cost": dict(item.get("cost") or {}),
            "cache_price_assumed": bool(item.get("cache_price_assumed")),
        })
        entry["models"] = set(
            part for part in str(item.get("model") or "").split("、") if part
        )
        judges[jid] = entry

    layers: dict[str, dict[str, Any]] = {
        key: {"tokens": dict((value or {}).get("tokens") or blank_usage()),
              "cost": dict((value or {}).get("cost") or {})}
        for key, value in (out.get("layers") or {}).items()
    }
    layers.setdefault("layer1a", {"tokens": blank_usage(), "cost": {}})
    layers.setdefault("layer1b", {"tokens": blank_usage(), "cost": {}})

    for group in comparison_payload.get("groups") or []:
        for round_payload in group.get("rounds") or []:
            for judge in round_payload.get("judges") or []:
                _add_judge(
                    judges, layers, phase="layer1b",
                    judge_id=str(judge.get("judge_id") or ""),
                    model=str(judge.get("model") or ""),
                    usage=normalize_usage(judge.get("usage") or {}),
                    ok=bool(judge.get("ok")),
                )

    judge_list = [_finish_entry(entry) for entry in judges.values()]
    judge_list.sort(key=lambda item: item["judge_id"])
    for layer in layers.values():
        layer["cost"] = {k: round(float(v), 6) for k, v in (layer.get("cost") or {}).items()}

    gold = copy.deepcopy(dict(out.get("gold") or {}))
    harness = copy.deepcopy(dict(out.get("harness") or {}))
    rate = _rate(out.get("usd_cny"))
    out.update({
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "judges": judge_list,
        "gold": gold,
        "harness": harness,
        "usd_cny": rate,
        "layers": {k: {"tokens": dict(v["tokens"]), "cost": dict(v["cost"])}
                   for k, v in layers.items()},
        "totals": _totals(judge_list, gold, harness, rate),
        "pricing": {k: dict(v) for k, v in config.EVAL_MODEL_PRICES.items()},
        "notes": _notes(judge_list, gold, harness, rate),
    })
    return out


def collect_usage(
    records: Sequence[Any],
    *,
    comparison_payload: Mapping[str, Any] | None = None,
    gold_rows: Sequence[Any] = (),
    gold_model: str = "",
    gold_harness: str = "",
    usd_cny: float | None = None,
) -> dict[str, Any]:
    """Aggregate harness, judge and Gold usage for the report.

    ``records`` is the evaluated-run list: harness cost is read straight from
    each ``RunMetrics`` so the ledger no longer starts at the judge call.
    """
    judges: dict[str, dict[str, Any]] = {}
    layers: dict[str, dict[str, Any]] = {"layer1a": {"tokens": blank_usage(), "cost": {}},
                                         "layer1b": {"tokens": blank_usage(), "cost": {}}}

    for record in records:
        for jid, output in (getattr(record, "judge_outputs", {}) or {}).items():
            _add_judge(
                judges, layers, phase="layer1a", judge_id=jid,
                model=str(getattr(output, "model", "") or ""),
                usage=normalize_usage(getattr(output, "usage", {}) or {}),
                ok=bool(getattr(output, "ok", False)),
            )

    for group in (comparison_payload or {}).get("groups") or []:
        for round_payload in group.get("rounds") or []:
            for judge in round_payload.get("judges") or []:
                _add_judge(
                    judges, layers, phase="layer1b",
                    judge_id=str(judge.get("judge_id") or ""),
                    model=str(judge.get("model") or ""),
                    usage=normalize_usage(judge.get("usage") or {}),
                    ok=bool(judge.get("ok")),
                )

    gold = {
        "harness": gold_harness or config.GOLD_HARNESS,
        "model": gold_model or "未标注",
        "runs": 0,
        "priced_runs": 0,
        "tokens": blank_usage(),
        "cost": {},
        "model_costs": {},
        "price_keys": [],
        "unpriced_runs": 0,
        "cache_price_assumed": False,
    }
    models: set[str] = set()
    for row in gold_rows or ():
        gold["runs"] += 1
        observed = str(getattr(row, "model", "") or "").strip()
        if observed:
            models.add(observed)
        usage = usage_from_trace_row(row)
        add_usage(gold["tokens"], usage)
        price = price_for(observed or gold_model)
        if not price:
            gold["unpriced_runs"] += 1
            continue
        key, price_row = price
        amount, assumed = _cost_for(usage, price_row)
        currency = str(price_row.get("currency") or "")
        _add_cost(gold["cost"], currency, amount)
        # 逐模型留痕：Gold 的回报模型未必是配置里钉的那个（本批实测就是网关
        # 回报的 deepseek-v4-1-flash-260910），金额是按哪条价目算的必须能查。
        _add_cost(gold["model_costs"].setdefault(observed or gold_model or "未标注", {}),
                  currency, amount)
        if key not in gold["price_keys"]:
            gold["price_keys"].append(key)
        gold["priced_runs"] += 1
        gold["cache_price_assumed"] = gold["cache_price_assumed"] or assumed
    if models:
        gold["model"] = "、".join(sorted(models))

    judge_list = [_finish_entry(entry) for entry in judges.values()]
    judge_list.sort(key=lambda item: item["judge_id"])
    for layer in layers.values():
        layer["cost"] = {k: round(float(v), 6) for k, v in (layer.get("cost") or {}).items()}

    harness = collect_harness(records)
    rate = _rate(usd_cny)
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "judges": judge_list,
        "gold": gold,
        "harness": harness,
        "usd_cny": rate,
        "layers": {k: {"tokens": dict(v["tokens"]), "cost": dict(v["cost"])}
                   for k, v in layers.items()},
        "totals": _totals(judge_list, gold, harness, rate),
        "pricing": {k: dict(v) for k, v in config.EVAL_MODEL_PRICES.items()},
        "notes": _notes(judge_list, gold, harness, rate),
    }


def selftest() -> list[str]:
    problems: list[str] = []
    usage = normalize_usage({"prompt_tokens": 1000, "completion_tokens": 200,
                             "prompt_tokens_details": {"cached_tokens": 400}})
    if usage["input_tokens"] != 600 or usage["cached_tokens"] != 400:
        problems.append("normalize_usage 未把缓存命中从输入中拆出")
    if usage["total_tokens"] != 1200:
        problems.append("normalize_usage 合计 token 不为 1200")
    for model in ("claude-opus-5-5", "qwen3.8-max", "claude-haiku-5-5"):
        if price_for(model) is None:
            problems.append(f"价格表缺少 {model}")
    # 带日期后缀的回报必须命中那条具体的价目，而不是被更短、更模糊的键截走。
    dated = price_for("deepseek-v4-1-flash-260910")
    if dated is None or dated[0] != "deepseek-v4.1-flash":
        problems.append("带版本后缀的模型名没有匹配到最具体的价格行")

    # --- 成本总账：一行 token、一笔钱，且能对上「记录成本」 -------------------
    class _Metrics:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    class _Record:
        def __init__(self, harness, telemetry, agents, metrics):
            self.harness = harness
            self.runlog = {"telemetry": telemetry, "agents": agents}
            self.metrics = metrics

    def _record(harness, prompt, cached, output, child_out=0.0):
        telemetry = {"model": "deepseek-v4.1-flash", "input_tokens": prompt,
                     "cached_read_tokens": cached, "output_tokens": output,
                     "total_tokens": prompt + output}
        agents = {"tokens": {"input": 0, "cached_read": 0, "output": child_out,
                             "total": child_out}} if child_out else {}
        fresh, cached_hit = fresh_and_cached(prompt, cached)
        price = config.price_for("deepseek-v4.1-flash")
        cost = (
            fresh * price["input"] + cached_hit * price.get("input_cached", price["input"])
            + output * price["output"]
        ) / 1_000_000.0
        if child_out:
            cost += child_out * price["output"] / 1_000_000.0
        metrics = _Metrics(
            harness=harness, ok=True, cost_priced=True, cost_cny=round(cost, 6),
            billable_tokens_parent=fresh + output,
            billable_tokens_subagent=child_out,
        )
        return _Record(harness, telemetry, agents, metrics)

    ledger = harness_ledger([
        _record("甲", 1000, 400, 200),
        _record("甲", 2000, 0, 100, child_out=500),
        _record("乙", 1000, 1000, 300),
    ])
    rows = {row["harness"]: row for row in ledger["platforms"]}
    if set(rows) != {"甲", "乙"}:
        problems.append("成本总账没有按平台各出一行")
    if rows.get("甲", {}).get("runs") != 2:
        problems.append("成本总账的平台运行数不对")
    if abs(float(rows.get("甲", {}).get("cost_delta") or 0)) > 1e-6:
        problems.append("成本总账重算值与记录成本对不上（留痕列应恒为 0）")
    tot = ledger["totals"]
    if abs(float(tot["cost"]) - sum(float(r["cost"]) for r in ledger["platforms"])) > 1e-6:
        problems.append("成本总账的合计不等于各平台之和")
    if abs(float(tot["cost"]) - float(tot["recorded_cost"])) > 1e-6:
        problems.append("成本总账合计与记录成本合计对不上")
    # 缓存命中只按缓存价计；「暂不设缓存价」的那条价目必须回退成输入价并留痕。
    haiku = price_for("claude-haiku-5-5")
    if haiku is None or _cost_for({"input_tokens": 0, "cached_tokens": 1_000_000,
                                   "output_tokens": 0}, haiku[1])[1] is not True:
        problems.append("缺缓存价的模型没有标记「按输入价估算」")

    # --- 动态 Gold 重定价：只认「有未定价运行」，也要能补部分定价的包 ---------
    stale = price_gold({
        "harness": "Claude", "model": "deepseek-v4-1-flash-260910", "runs": 3,
        "tokens": {"input_tokens": 1_000_000, "cached_tokens": 0,
                   "output_tokens": 0, "total_tokens": 1_000_000},
        "cost": {}, "unpriced_runs": 3,
    })
    if abs(float((stale.get("cost") or {}).get("CNY") or 0) - 2.0) > 1e-6:
        problems.append("动态 Gold 没有按当前价目补算出成本")
    if not stale.get("formula"):
        problems.append("动态 Gold 补算后没有留下算式")
    kept = price_gold({
        "tokens": {"total_tokens": 100}, "cost": {"USD": 1.0}, "unpriced_runs": 0,
    })
    if kept.get("cost") != {"USD": 1.0}:
        problems.append("已定价且无缺口时不该重算动态 Gold 成本")
    return problems
