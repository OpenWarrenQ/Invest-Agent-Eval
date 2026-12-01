# -*- coding: utf-8 -*-
"""Tool-name normalisation and necessary-tool parsing (Layer 2 §12.1/§12.2).

功能路径 ``S_path = 5 × (0.4T + 0.6P)`` 的两项都需要一个**权威分母**：

* ``T`` 的分母是「总工具调用数」——直接来自运行记录，不需要合同。
* ``P`` 的分母是「合同冻结的必要工具数」——来源是题集工作簿逐题的
  **必有数据工具**，经本模块归一后冻结进过程合同。

「本题必有哪几支数据工具」在资产里的落点是逐题的**「六｜技术执行要求」→
「模式/能力路径/工具参考」**那一格（形如 ``参考工具（非强制）：A（说明）；历史别名X、Y。``），
旧版题集把它单列成 ``03_12题技术指标／参考工具（非强制）`` 一列。两种写法本模块都认：
:func:`extract_reference_cell` 从整格里切出工具段，再交给 :func:`parse_required_tools`。

不同平台对同一个工具的叫法不同（有的写网关名 ``mcp__gildata__FinQuery``，
题集里写 ``FinQuery``）。**不归一就会把「大家都调了同一支工具」判成「各调了
不同的工具」**——这是本模块存在的唯一理由。

归一规则（顺序执行，都对大小写不敏感）：

1. 去掉网关前缀 ``mcp__<server>__``；
2. 只保留字母、数字与 CJK（``SmartStockSelection`` → ``smartstockselection``）；
3. 查 ``[layer2.tool_aliases]``（配置文件）里的跨平台同义映射。

别名与可选的判定**不写死在代码里**，而是从题集原文解析：

* ``B（历史别名）`` / ``历史别名A、B``：``B`` 与本格代表工具同义，**不重复计数**；
* ``A（可选）`` / ``A可作为补充``：``A`` 是可选工具，**不进分母**。

去前缀后仍不同名的同义工具（如 ``news`` 与 ``NewsDataQuery``）
机器判不出来，只能人工甄别，所以这类映射放配置文件而不是写死在代码里。

这样「哪些是必要工具」始终以题集资产为准，改题只改工作簿。
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

from eval_suite.core import config as C

#: ``mcp__<server>__<tool>``：网关命名空间前缀，逐层可嵌套。
_MCP_PREFIX = re.compile(r"^mcp__[^_]+__")
_PAREN = re.compile(r"[（(]([^）)]*)[）)]")
#: 只保留字母、数字与 CJK：题集里也能出现中文工具名（如「工具A」），
#: 把 CJK 一并抹掉会让它们在归一后互相撞名。
_NON_ALNUM = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")

#: 整格表示「本题不需要工具」的写法。各轮题集的措辞不一样：
#: Smoke12 写 ``无需工具``，ARCH 第二轮写 ``无需取数工具（题面给定数据）``。
_NO_TOOL = (
    "无需工具", "不需要工具", "无须工具", "无需调用工具", "无工具",
    "无需取数工具", "无需调用取数工具", "不需要取数工具", "无需外部工具",
    "无需调用任何工具", "无需任何工具", "无需外部取数工具",
)
#: 去掉这些整格占位符后为空也算「不需要工具」。
_BLANK = ("", "—", "-", "－", "/", "无", "n/a", "na", "none", "未知")

_OPTIONAL_MARKS = ("可选", "非强制", "可选)")
_ALIAS_MARKS = ("历史别名", "别名", "旧名", "曾用名")
#: 「A可作为补充」这类**后缀**写法（题卡里常见）：与括注「可选」同义，不进分母。
_SUPPLEMENT_MARKS = ("可作为补充", "作为补充", "可作为备选", "作为备选", "可选补充")

#: 题卡「模式/能力路径/工具参考」整格里，工具清单的起点。
_REF_MARKERS = ("参考工具（非强制）", "参考工具(非强制)", "参考工具")
#: 工具清单之后的样板句（「允许使用能力等价的其他工具；不得因工具名称不同直接扣分」）。
#: 从这些词开始的内容一律不属于工具清单，否则会被当成工具名。
_BOILERPLATE = ("允许使用", "不得因", "不强制", "具体工具名", "厂商工具")
#: ``历史别名A、B`` 这类**行内**别名声明（改成括注形式后由主循环处理）。
_ALIAS_DECL = re.compile(r"(?:历史别名|别名|旧名|曾用名)\s*[:：]?\s*([^。；;]+)")
#: 一个括号组。行内别名改写只在**括号外**做——``（历史别名）`` 那种写法本身就是
#: 目标形态，再改一次会把它拆坏。
_PAREN_GROUP = re.compile(r"[（(][^）)]*[）)]")
#: 括号里的分隔符（``、`` ``，``）不该被当成工具分隔符：``（成交额、规模与指数）``
#: 是一句说明，不是两支工具。旧实现按字符切，会把「规模与指数」切成一支工具。
_OPEN_PAREN = "（("
_CLOSE_PAREN = "）)"
_HARD_SEP = "\n；;"
_SOFT_SEP = "，,、|"


def normalize_tool_name(name: Any) -> str:
    """把任意平台/网关写法的工具名压成可比较的规范名。

    只做「同义收敛」，不做同义词推断：``FinancedataAPI`` 与
    ``FinDataFallbackQuery`` 归一后依旧不同名，是否等价由题集的
    「（历史别名）」括注显式声明。
    """
    text = str(name or "").strip().lower()
    if not text:
        return ""
    text = _MCP_PREFIX.sub("", text)
    text = _NON_ALNUM.sub("", text)
    return text


def _split_tokens(raw: Any) -> list[str]:
    """按分隔符切词，但**括号内的分隔符不算**（见 ``_OPEN_PAREN`` 的说明）。"""
    text = str(raw or "").strip()
    if not text:
        return []
    out: list[str] = []
    buf: list[str] = []
    depth = 0
    for char in text:
        if char in _OPEN_PAREN:
            depth += 1
        elif char in _CLOSE_PAREN:
            depth = max(0, depth - 1)
        if char in _HARD_SEP or (depth == 0 and char in _SOFT_SEP):
            if buf:
                out.append("".join(buf))
                buf = []
            continue
        buf.append(char)
    if buf:
        out.append("".join(buf))
    return [item.strip() for item in out if item.strip()]


def extract_reference_cell(raw: Any) -> str:
    """从题卡「模式/能力路径/工具参考」整格里切出**工具清单段**。

    那一格是一句话套一句话::

        指定模式=Direct；预期能力路径=…。不强制具体厂商工具名。
        参考工具（非强制）：FinQuery（A股实时/日行情）；网关写法 mcp__gildata__FinQuery。
        允许使用能力等价的其他工具；不得因工具名称不同直接扣分。

    只有 ``参考工具（非强制）：`` 之后、样板句之前的那一段是工具清单。整格丢给
    :func:`parse_required_tools` 会把「指定模式=Direct」也当成一支工具名。
    题集本来就把工具单列成一列（旧版 ``03_12题技术指标／参考工具（非强制）``）时，
    本函数原样返回——那种写法里没有这些样板话。
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    for marker in _REF_MARKERS:
        index = text.find(marker)
        if index >= 0:
            text = text[index + len(marker):].lstrip("：: 　\t")
            break
    end = len(text)
    for marker in _BOILERPLATE:
        index = text.find(marker)
        if index >= 0:
            end = min(end, index)
    return text[:end].strip("　 \t\n；;。")


def _inline_alias_declarations(text: str) -> str:
    """把 ``历史别名A、B`` 改写成 ``A（历史别名）、B（历史别名）``。

    技术指标页写 ``B（历史别名）``，题卡写 ``历史别名A、B``——同一件事两种写法。
    改写之后主解析循环只需认一种，避免为第二种写法再养一套规则。

    只改**括号外**的文本：``StockMultipleFactorFilter（历史别名）`` 已经是目标形态，
    连它一起改会先把 ``别名）`` 吃掉，再归一出一个叫「历史」的工具。
    """
    def replace(match: "re.Match[str]") -> str:
        names = [n.strip("　 ）)") for n in re.split(r"[、,，/|]", match.group(1))]
        kept = [n for n in names if n]
        return "、".join(f"{n}（历史别名）" for n in kept)

    parts = _PAREN_GROUP.split(text)
    groups = _PAREN_GROUP.findall(text)
    out: list[str] = []
    for index, part in enumerate(parts):
        out.append(_ALIAS_DECL.sub(replace, part))
        if index < len(groups):
            out.append(groups[index])
    return "".join(out)


def _marks(token: str) -> tuple[str, list[str]]:
    """返回 ``(去括注的工具名, 括注标记列表)``。"""
    marks = _PAREN.findall(token)
    name = _PAREN.sub("", token).strip()
    return name, [m.strip() for m in marks]


def parse_required_tools(raw: Any) -> dict[str, Any]:
    """把题集「参考工具（非强制）」原文解析成必要工具集合。

    返回::

        {
          "required":  [规范名...],          # 进分母的同义代表
          "optional":  [规范名...],          # 括注「可选」，不进分母
          "aliases":   {规范名: 代表规范名},  # 「历史别名」声明的同义
          "raw":       原文,
          "needs_tools": bool,               # False=本题不需要工具
        }
    """
    text = str(raw or "").strip()
    result: dict[str, Any] = {
        "required": [], "optional": [], "aliases": {}, "raw": text,
        "needs_tools": True,
    }
    if not text or text.lower() in _BLANK or any(m in text for m in _NO_TOOL):
        result["needs_tools"] = False
        return result
    text = _inline_alias_declarations(text)

    required: list[str] = []
    optional: list[str] = []
    aliases: dict[str, str] = {}
    # 别名指向**本格的代表工具**，也就是第一个列出的主工具。取「上一支」会出错：
    # 实测 ``SmartFundSelection；FinQuery；FundMultipleFactorFilter（历史别名）`` 里
    # 别名跟在一支**无关**的主工具后面，按位置映射会把它挂到 FinQuery 上。
    primary = ""

    for token in _split_tokens(text):
        # 「A可作为补充」：先摘掉后缀再归一，否则 ``可作为补充`` 会被并进工具名。
        supplement = any(mark in token for mark in _SUPPLEMENT_MARKS)
        for mark in _SUPPLEMENT_MARKS:
            token = token.replace(mark, "")
        name, marks = _marks(token)
        norm = normalize_tool_name(name)
        if not norm:
            continue
        is_alias = any(any(m in mark for m in _ALIAS_MARKS) for mark in marks)
        is_optional = any(any(m in mark for m in _OPTIONAL_MARKS) for mark in marks)
        if is_alias and primary:
            # 别名：与本格代表工具同义，只登记映射，不进分母。
            aliases[norm] = primary
            continue
        if is_optional or supplement:
            optional.append(norm)
            continue
        if norm not in required:
            required.append(norm)
        if not primary:
            primary = norm

    # 别名也可能指向更早出现的工具名：若别名本身没声明过，跳过即可。
    result["required"] = required
    result["optional"] = [o for o in optional if o not in required]
    # 自反映射（``mcp__gildata__SmartStockSelection`` 归一回代表工具本身）不进表：
    # 它不改变任何判定，留着只会让冻结合同里多出一条读不懂的别名。
    result["aliases"] = {a: b for a, b in aliases.items() if b in required and a != b}
    result["needs_tools"] = bool(required)
    return result


def canonical(name: Any, aliases: Mapping[str, str] | None = None) -> str:
    """规范名 → 同义代表名（无别名时即规范名本身）。

    映射有两个来源，题集声明的优先于配置文件：配置里的
    ``[layer2.tool_aliases]`` 是「跨平台叫法不同但能力相同」的人工甄别结果
    （如 ``news`` ↔ ``NewsDataQuery``），题集声明的是资产自己写下的同义。
    """
    norm = normalize_tool_name(name)
    merged = {**config_aliases(), **(aliases or {})}
    return str(merged.get(norm, norm))


def config_aliases() -> dict[str, str]:
    """配置文件 ``[layer2.tool_aliases]`` 里的跨平台同义映射（规范名 → 规范名）。"""
    raw = getattr(C, "LAYER2_TOOL_ALIASES", None) or {}
    out: dict[str, str] = {}
    for key, value in dict(raw).items():
        left, right = normalize_tool_name(key), normalize_tool_name(value)
        if left and right and left != right:
            out[left] = right
    return out


def matched_required_tools(
    required: Iterable[str],
    invoked: Iterable[str],
    aliases: Mapping[str, str] | None = None,
) -> tuple[list[str], list[str]]:
    """返回 ``(已命中的必要工具, 未命中的必要工具)``，两边都取规范名。

    ``required`` 与 ``invoked`` 都先过 :func:`canonical`，所以别名命中
    （Agent 调了别名）也算命中代表工具。
    """
    invoked_set = {canonical(n, aliases) for n in invoked if normalize_tool_name(n)}
    hit, miss = [], []
    for name in required:
        target = canonical(name, aliases)
        (hit if target in invoked_set else miss).append(target)
    return hit, miss


def is_failed_call(call: Mapping[str, Any]) -> bool:
    """单次工具调用是否失败。

    判定与三个跑批脚本自带的预检**同源**（``error`` 非空，或状态属于失败态），
    否则「跑批自报 0 失败」与「本模块算出有失败」会互相打架。
    """
    if str(call.get("error") or "").strip():
        return True
    status = str(call.get("status") or "").strip().lower()
    if not status:
        return False
    if status in {str(s).lower() for s in C.TOOL_FAILURE_STATUSES}:
        return True
    return any(mark in status for mark in C.TOOL_FAILURE_SUBSTRINGS)


def tool_stats(calls: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """汇总一组工具调用：总数、失败数、成功率、规范名清单。"""
    calls = list(calls)
    names = [normalize_tool_name(c.get("name")) for c in calls]
    names = [n for n in names if n]
    failed = sum(1 for c in calls if is_failed_call(c))
    total = len(calls)
    return {
        "total": total,
        "failed": failed,
        "ok": total - failed,
        "success_rate": (None if total == 0 else (total - failed) / total),
        "names": names,
    }


def subagent_tool_calls(run: Mapping[str, Any]) -> list[dict[str, Any]]:
    """子 Agent 逐次调用（``runlog["agents"]["items"][*]["tool_calls"]``）。

    与父会话的 ``runlog["tool_calls"]`` 字段完全一致（``name/args/status/error``），
    但挂在各子会话下。``agents.items`` 整块缺席 = **未采集**，返回空列表；
    这与「子 Agent 没调工具」是两回事，调用方要自己区分（见 ``run_tool_calls``）。
    """
    calls: list[dict[str, Any]] = []
    items = (run.get("agents") or {}).get("items") or []
    for item in items:
        if isinstance(item, Mapping):
            calls.extend(c for c in (item.get("tool_calls") or [])
                         if isinstance(c, Mapping))
    return calls


def run_tool_calls(run: Mapping[str, Any], *,
                   include_subagents: bool | None = None) -> dict[str, Any]:
    """一次运行的全部工具调用：父会话 + 子 Agent。

    **子 Agent 调了工具也算调用**（用户口径）。子 Agent 是这道题的解题手段之一，
    只统计父会话会得出「一次工具都没调」这种与原始 trace 明显矛盾的数字——
    实测 90 条记录里有 36 条的必含工具**只在子 Agent 里**被调用过。

    ``include_subagents=None`` 时读 ``[layer2] count_subagent_tool_calls``。
    """
    if include_subagents is None:
        include_subagents = bool(getattr(C, "LAYER2_COUNT_SUBAGENT_TOOL_CALLS", True))
    parent = [c for c in (run.get("tool_calls") or []) if isinstance(c, Mapping)]
    child = subagent_tool_calls(run) if include_subagents else []
    return {
        "parent": parent,
        "subagent": child,
        "calls": parent + child,
        "parent_count": len(parent),
        "subagent_count": len(child),
        "included_subagents": bool(include_subagents),
        #: ``agents.items`` 在不在。缺了说明子会话未采集，报告里要与「没调工具」分开说。
        "subagents_captured": bool((run.get("agents") or {}).get("items")),
    }


def selftest() -> list[str]:
    problems: list[str] = []
    if normalize_tool_name("mcp__gildata__FinQuery") != "finquery":
        problems.append("网关前缀 mcp__<server>__ 未剥离")
    if normalize_tool_name(" FinQuery ") != "finquery":
        problems.append("空白未清理")

    parsed = parse_required_tools("SmartStockSelection；StockMultipleFactorFilter（历史别名）")
    if parsed["required"] != ["smartstockselection"]:
        problems.append("「历史别名」未折叠：应只剩代表工具")
    if parsed["aliases"].get("stockmultiplefactorfilter") != "smartstockselection":
        problems.append("别名映射未建立")

    # 别名跟在无关主工具后，仍须指向本格代表工具（实测 V22-020 的形状）。
    trailing = parse_required_tools(
        "SmartFundSelection；FinQuery；FundMultipleFactorFilter（历史别名）")
    if trailing["required"] != ["smartfundselection", "finquery"]:
        problems.append("尾部别名不应作为主工具进分母")
    if trailing["aliases"].get("fundmultiplefactorfilter") != "smartfundselection":
        problems.append("尾部别名应指向本格代表工具，而非紧邻的主工具")

    opt = parse_required_tools("FinQuery；FinDataFallbackQuery；MacroIndustryData（可选）")
    if opt["required"] != ["finquery", "findatafallbackquery"]:
        problems.append("「可选」工具误入分母")
    if "macroindustrydata" not in opt["optional"]:
        problems.append("「可选」工具未登记进 optional")

    # ---- 题卡「模式/能力路径/工具参考」整格的两种写法 ----
    cell = ("指定模式=Direct；预期能力路径=行情生成器：证券、价格类型、时点、币种、市场阶段。"
            "不强制具体厂商工具名。\n"
            "参考工具（非强制）：FinQuery（A股实时/日行情）；历史别名mcp__gildata__FinQuery。"
            "允许使用能力等价的其他工具；不得因工具名称不同直接扣分。")
    segment = extract_reference_cell(cell)
    if segment != "FinQuery（A股实时/日行情）；历史别名mcp__gildata__FinQuery":
        problems.append("题卡工具段未切干净：" + segment)
    card = parse_required_tools(segment)
    if card["required"] != ["finquery"]:
        problems.append("题卡写法：必要工具应只剩 finquery，实际 " + repr(card["required"]))
    # 别名声明里的 FinQuery 归一后就是代表工具本身，映射是自反的、被过滤掉；
    # 这里要验的是**行为**：调用 FinQuery 仍算命中。
    if matched_required_tools(card["required"], ["FinQuery"])[1]:
        problems.append("题卡写法：FinQuery 应算命中 FinQuery")

    # 同一格里的括注说明含 ``、``：不能被切成两支工具（实测 V22-020 的形状）。
    described = parse_required_tools(
        "SmartFundSelection（ETF筛选）；FinQuery（成交额、规模与指数）；"
        "历史别名LegacyFundFilter。")
    if described["required"] != ["smartfundselection", "finquery"]:
        problems.append("括注说明里的顿号被误当分隔符：" + repr(described["required"]))
    if described["aliases"].get("legacyfundfilter") != "smartfundselection":
        problems.append("行内别名应指向本格代表工具的规范名")
    if "smartfundselection" not in matched_required_tools(
            described["required"], ["LegacyFundFilter"],
            described["aliases"])[0]:
        problems.append("调历史别名应算命中代表工具")

    # 「A可作为补充」与括注「可选」同义。
    supplement = parse_required_tools("AnnouncementData；FinDataFallbackQuery可作为补充")
    if supplement["required"] != ["announcementdata"]:
        problems.append("「可作为补充」未从分母剔除")
    if supplement["optional"] != ["findatafallbackquery"]:
        problems.append("「可作为补充」未登记进 optional")

    # 题卡整格写「无需工具」时，后面那句解释不能变成工具名。
    none_cell = extract_reference_cell(
        "参考工具（非强制）：无需工具。题面已经提供全部静态事实。"
        "允许使用能力等价的其他工具；不得因工具名称不同直接扣分。")
    if parse_required_tools(none_cell)["needs_tools"]:
        problems.append("题卡「无需工具」应判为无需工具")

    # 配置文件里的跨平台同义（news ↔ NewsDataQuery）。
    alias_hit, alias_miss = matched_required_tools(
        ["newsdataquery"], ["news"], config_aliases())
    if alias_miss or alias_hit != ["newsdataquery"]:
        problems.append("配置里的跨平台同义映射未生效")

    if parse_required_tools("无需工具")["needs_tools"]:
        problems.append("「无需工具」应判为无需工具")
    if parse_required_tools("")["needs_tools"]:
        problems.append("空格应判为无需工具")

    hit, miss = matched_required_tools(
        ["finquery", "announcementdata"],
        ["mcp__gildata__FinQuery", "AnnouncementData"],
    )
    if sorted(hit) != ["announcementdata", "finquery"] or miss:
        problems.append("跨平台工具命中判定错误")

    if not is_failed_call({"status": "failed"}):
        problems.append("status=failed 应判失败")
    if is_failed_call({"status": "completed", "error": ""}):
        problems.append("completed 且无 error 不应判失败")
    if not is_failed_call({"status": "completed", "error": "boom"}):
        problems.append("有 error 应判失败")

    stats = tool_stats([{"name": "a", "status": "completed"},
                        {"name": "b", "status": "failed"}])
    if stats["success_rate"] != 0.5:
        problems.append("成功率计算错误")
    if tool_stats([])["success_rate"] is not None:
        problems.append("零调用时成功率应为 None 而非 0")

    # 子 Agent 的调用要并进总数与命中清单。
    merged = run_tool_calls({
        "tool_calls": [{"name": "FinQuery", "status": "completed"}],
        "agents": {"items": [
            {"tool_calls": [{"name": "AnnouncementData", "status": "completed"},
                            {"name": "News", "status": "failed"}]},
        ]},
    })
    if merged["parent_count"] != 1 or merged["subagent_count"] != 2:
        problems.append("父子会话调用数拆分错误")
    if not merged["subagents_captured"]:
        problems.append("有子会话明细时应判为已采集")
    merged_stats = tool_stats(merged["calls"])
    if merged_stats["total"] != 3 or merged_stats["failed"] != 1:
        problems.append("子 Agent 调用未并进 T 的分子分母")
    if run_tool_calls({"tool_calls": []})["calls"]:
        problems.append("无子会话清单时不应凭空造调用")
    return problems


__all__ = [
    "normalize_tool_name", "parse_required_tools", "canonical", "config_aliases",
    "matched_required_tools", "extract_reference_cell", "is_failed_call",
    "tool_stats", "subagent_tool_calls", "run_tool_calls", "selftest",
]
