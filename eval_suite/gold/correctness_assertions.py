"""逐题手工策展的正确性判据（``gold_assertions`` 的**人工**实现）。

## 为什么需要这个文件

自动从 MCP 返回里推「哪些数该核」失败了六版，每一版都能实测出反例：

| 版本 | 做法 | 实测反例 |
|---|---|---|
| v1 | 摊平 ``gold_snapshot.facts`` 全部标量 | LEG-027 摊出 3788 个标量，回答「886 只」被算成 0.26%，三家全 0 |
| v2 | 用策展 ``gold_evidence`` | 方向对，但冻结在 2026-09-15，与本批不同期 |
| v3 | 挑「结论行」 | 换个表形状就挑错行 |
| v4 | 挑「表头字段」 | 同上 |
| v5 | 只取非表格行 | 同上 |
| v6 | 反向核对（回答报的数在不在当期 Gold 里） | 量的是「我那次取数恰好包含哪些数」；LEG-027 汇总值落在被截断区间，答对判 19% |

**根因**：MCP 返回是任意形状宽表，Gold 值动辄上千；而「回答该复现哪些数」
是**语义判断**。从任意表格形状自动推语义，每换一种形状错一次。

**结论**：判据必须**逐题手工策展**——人定一次，冻结成 JSON，适配器只做逐字比对。
本模块就是那一次策展的落点与执行器。

## 策展的三条纪律

1. **只收「关键结论」**。每题的已采纳 Gold 通常有 5–9 个可核值；
   全收会把「答得基本对」判成错（LEG-017 的 09:59 快照就没必要逐字复现）。
2. **每组给容差**，不给就按逐字（相对容差 ``tol`` 与绝对容差 ``abs_tol``）。
   金融数值要看单位：亿元级给 2%，小数点位给 0.01。
3. **不补零**。Gold 里没有的项不列入；题面不要求的口径（如 LEG-033 的
   行业涨跌）不列。可核组少于 ``min_groups`` 就退回 ``unknown``。

## 时间绑定

每条断言记 ``run_as_of``，与 ``runlog.batch_as_of`` 对齐。冻结 Gold 停在
2026-09-15，本批跑在 10-10；**不同期即拒绝出分**，退回 ``unknown``——
拿 9-15 的 Gold 判 10-09 的答案会把三家全判 0，而且从输出上看不出判错。

## 归属

``bundle_index.json`` 里 12 题的 ``correctness`` 全是 ``validator_only``，
所以正确性**不能**推给 Judge，必须由 Validator 出分。这也是本模块存在的
硬约束：不是「宁可手工」，是**没有别的路**。

`IRAB-001` 比较特殊：题面是开放研究，Gold 只冻结论证结构与事实锚点，
所以它的 correctness 归到 ``research_quality`` 那一侧，本表只列
「必答内容是否覆盖」的锚点，不给数值容差。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "harness-correctness-assertions/1.0.0"

#: 与冻结 Gold 同一条时间纪律的标签。
UNKNOWN_ALL_MISSED = "GOLD_CONTRADICTION"
UNKNOWN_TIME = "GOLD_TIME_CONFOUNDED"
UNKNOWN_MISSING = "GOLD_COMPARISON_MISSING"


def load(run_dir: Any) -> dict[str, Any] | None:
    """读本批的策展断言。找不到返回 ``None``，由调用方决定回退行为。"""
    path = Path(run_dir) / "03_compiled_assets" / "correctness_assertions.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError, TypeError):
        return None
    if not isinstance(data, dict) or not data.get("tasks"):
        return None
    return data


def _text(value: Any) -> str:
    return str(value if value is not None else "")


def _strip_thousands(s: str) -> str:
    return s.replace(",", "")


def _to_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    raw = _strip_thousands(_text(value)).strip().rstrip("%")
    m = re.fullmatch(r"-?\d+(?:\.\d+)?", raw)
    return float(raw) if m else None


def _numbers_in(text: str) -> list[float]:
    """回答里出现的所有数值（去千分位）。用于容差比对。"""
    out: list[float] = []
    for raw in re.findall(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?", text):
        try:
            out.append(float(_strip_thousands(raw)))
        except ValueError:
            continue
    return out


def _hit(value: Any, texts: list[str]) -> bool:
    """回答里有没有出现这个值（先逐字，再容差）。"""
    forms = {_text(value).strip(), _strip_thousands(_text(value)).strip()}
    num = _to_float(value)
    if num is not None:
        forms.add(f"{num:g}")
        if abs(num - round(num)) < 1e-9:
            forms.add(f"{int(round(num))}")
    for form in forms:
        if form and any(form in t for t in texts):
            return True
    return False


def _hit_number(
    value: Any, texts: list[str], *, rel_tol: float, abs_tol: float
) -> bool:
    """数值断言：逐字命中，或在容差内命中。

    容差只用于**同一个数**的写法差异（369.65 / 369.7、3.6965e2），
    不做单位换算——那要认定回答用的哪个单位，属于猜，违反「取不到就留空」。
    """
    if _hit(value, texts):
        return True
    expected = _to_float(value)
    if expected is None:
        return False
    limit = max(abs(expected) * rel_tol, abs_tol)
    for got in _numbers_in("\n".join(texts)):
        if abs(got - expected) <= limit:
            return True
    return False


def _text_hit(group: dict[str, Any], texts: list[str], compact: list[str]) -> bool:
    """文本锚点组：任一同义词出现即算命中。"""
    for kw in group.get("any_of") or []:
        kw = _text(kw).strip()
        if not kw:
            continue
        if any(kw in t for t in texts):
            return True
        if any(_strip_thousands(kw) in c for c in compact):
            return True
    return False


def _expected_in_group(group: dict[str, Any]) -> list[Any]:
    """一组里要核的期望值：``facts``（逐项核）或单个 ``expect``。"""
    if isinstance(group.get("facts"), list):
        return list(group["facts"])
    if "expect" in group:
        return [group["expect"]]
    return []


def evaluate_task(
    spec: dict[str, Any],
    answer: str,
    run_as_of: str,
) -> dict[str, Any]:
    """对一道题的回答做策展断言核对。

    返回 ``{status, value, observed, evidence, root_cause_id}``，
    与冻结引擎 ``_base_outcome`` 同构。
    """
    groups = list(spec.get("groups") or [])
    if not groups:
        return {
            "status": "unknown", "value": None, "observed": {},
            "evidence": "该题未策展可核断言",
            "root_cause_id": UNKNOWN_MISSING,
        }

    # 时间闸：策展断言绑定某个 run_as_of，不同期即拒绝出分。
    bound = _text(spec.get("run_as_of") or "").strip()
    if bound and run_as_of.strip() and bound[:10] != run_as_of.strip()[:10]:
        return {
            "status": "unknown", "value": None,
            "observed": {"assertion_run_as_of": bound, "run_as_of": run_as_of},
            "evidence": (f"策展断言绑定 {bound}，本次运行 {run_as_of}，"
                         f"不同期不适用"),
            "root_cause_id": UNKNOWN_TIME,
        }

    texts = [answer, re.sub(r"[\s,]", "", answer)]
    compact = [texts[1]]

    checks: list[dict[str, Any]] = []
    for i, group in enumerate(groups):
        kind = _text(group.get("kind") or "number")
        label = _text(group.get("label") or f"group[{i}]")
        rel_tol = float(group.get("rel_tol", spec.get("rel_tol", 0.02)))
        abs_tol = float(group.get("abs_tol", spec.get("abs_tol", 0.01)))

        if kind == "text":
            hit = _text_hit(group, texts, compact)
            detail = {"kind": "text", "any_of": group.get("any_of") or []}
        elif kind == "any_number":
            # 「这一组里任意一个数出现即可」——用于集合型答案
            # （如 LEG-027 的只数、LEG-022 的入选代码），不要求逐个复现。
            vals = _expected_in_group(group)
            hit = any(_hit(v, texts) for v in vals)
            detail = {"kind": "any_number", "values": vals}
        else:
            vals = _expected_in_group(group)
            hits = [_hit_number(v, texts, rel_tol=rel_tol, abs_tol=abs_tol)
                    for v in vals]
            # 组内**大部分**命中即算这组过：一个要点常带多个数
            # （「营业收入819.32亿元、同比+12.4%」），要求逐个全中
            # 会把答得基本对的判成错。过半是保守下限。
            need = group.get("need")
            need = len(vals) if need is None else int(need)
            hit = sum(1 for h in hits if h) >= need
            detail = {"kind": kind, "values": vals, "hits": hits, "need": need}

        checks.append({
            "label": label, "hit": bool(hit),
            "note": _text(group.get("note") or ""), **detail,
        })

    total = len(checks)
    passed = sum(1 for c in checks if c["hit"])
    min_groups = int(spec.get("min_groups", 1))
    if total < min_groups:
        return {
            "status": "unknown", "value": None,
            "observed": {"groups": total, "min_groups": min_groups},
            "evidence": f"可核断言仅 {total} 组（<{min_groups}），不足以判正确性",
            "root_cause_id": UNKNOWN_MISSING,
        }

    ratio = passed / total
    score = _score_from_ratio(ratio, spec.get("bands"))
    status = "pass" if score >= 5 else "fail"
    missed = [c["label"] for c in checks if not c["hit"]]
    evidence = (
        f"策展断言核对：{passed}/{total} 组命中（{ratio:.0%}）"
        f"｜基准日 {spec.get('base_date') or bound or '未标注'}｜"
        f"策略 {spec.get('policy') or 'curated'}"
    )
    if missed:
        evidence += f"；未命中：{', '.join(missed[:5])}"
    return {
        "status": status, "value": score,
        "observed": {
            "source": "curated_assertions",
            "policy": spec.get("policy") or "curated",
            "base_date": spec.get("base_date"),
            "groups": total, "passed": passed,
            "ratio": round(ratio, 4), "missed": missed,
            "checks": checks,
        },
        "evidence": evidence,
        "root_cause_id": None if status == "pass" else UNKNOWN_ALL_MISSED,
    }


_BANDS_FALLBACK: list[dict[str, Any]] = [
    {"minimum_ratio": 1.0, "score_0_5": 5},
    {"minimum_ratio": 0.9, "score_0_5": 4},
    {"minimum_ratio": 0.75, "score_0_5": 3},
    {"minimum_ratio": 0.5, "score_0_5": 2},
    {"minimum_ratio": 1e-09, "score_0_5": 1},
    {"minimum_ratio": 0.0, "score_0_5": 0},
]


def _score_from_ratio(ratio: float, bands: Any) -> float:
    """与冻结引擎 ``_score_from_ratio`` 同口径。分档默认取合同值。"""
    ordered = bands if isinstance(bands, list) and bands else _BANDS_FALLBACK
    bounded = min(1.0, max(0.0, float(ratio)))
    for band in sorted(ordered, key=lambda b: float(b["minimum_ratio"]), reverse=True):
        if bounded + 1e-12 >= float(band["minimum_ratio"]):
            return float(band["score_0_5"])
    return 0.0
