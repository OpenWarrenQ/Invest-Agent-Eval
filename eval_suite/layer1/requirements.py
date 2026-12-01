"""Layer 1A §9.2「要求展开」：把题卡拆成带绑定字段的原子要求。

方案 §9.2 的第 2 步要求把题面拆成带 ``requirement_id、importance、
acceptance_rule、primary_dimension`` 的**原子要求**；§9.4 进一步要求每条
Validator 规则绑定 ``rule_id、requirement_id/claim_id、dimension、importance、
expected、actual、evidence_refs、status、reason_code、score_effect``。

实测本批（2026-10-14 跑批）这十项里有两项半是空的：

* ``requirement_id`` / ``claim_id`` —— 无。``task_contract.must`` 是纯字符串
  数组，``contract.json.task_specs`` 只有 ``rules`` 一个键；
* ``importance`` —— 只有引擎硬写的 ``severity: "score_or_cap"``，那不是重要性；
* ``evidence_refs`` —— 引擎输出 19 个键里没有这一项（``expected_ref`` 是
  ``contract_ref#check_id`` 指针，回答的是"规则写在哪"，不是"依据是什么"）。

**权威来源不是冻结合同，而是题卡。** 题卡里三处文本已经是结构化的：

* ``question.validator_elements`` —— 「Validator必核要素」的**编号分组**，
  组内任一表达命中即可，组间原则上全部覆盖；
* ``question.must_hit_text`` —— 带 ``【Validator可核】`` / ``【人工Judge】``
  归属标签的逐条要求；
* ``question.hardgate_text`` —— 本题 HardGate 触发条件（``HG_*/P0|P1``）。

已逐题实测（12/12）：``validator_elements`` 的编号项数 == 冻结合同
``VAL-<TID>-COVERAGE.keyword_groups`` 的组数 == ``must_hit_text`` 里
``【Validator可核】`` 的行数 == 头部声明的「第五部分N项」。**四路同数**，
所以组与编号可以按序号逐位绑定，不需要任何猜测。

本模块只**派生**，不改分：它产出的结构写进编译资产的 ``task.json``
（``task_contract.requirements``）与 ``validators.json``（``bindings``），
冻结引擎完全不读这两个键（实测 0 命中），因此既有分数一个都不动——这是
有意的，理由见 ``requirement_bindings`` 的 docstring：给一个**不改变任何分数**
的绑定，比为了"看起来完整"去动冻结规则要诚实得多。

口径：本模块对外一律用**正式口径 metric_id**（``L1_COVERAGE``），落盘到
``asset_root/assets/<tid>/`` 时才翻成英文短名（该树是线格式，冻结引擎按短名
匹配；见 ``config`` 顶部的两层口径说明）。
"""
from __future__ import annotations

import re
from typing import Any, Iterable

from eval_suite.core import config

#: 「Validator必核要素」里的编号行：``1. 证券实体：恒生电子或证券代码600570``。
_ELEMENT_ROW = re.compile(r"^\s*(\d+)[.、]\s*(.+?)\s*$", re.M)
#: ``must_hit_text`` 的归属标签行。
_TAGGED_ROW = re.compile(r"^[•\-\*]?\s*【(Validator可核|人工Judge)】\s*(.+?)\s*$", re.M)
#: ``hardgate_text`` 的 ``HG_XXX/P0：说明`` 三元组。
_HARDGATE_ROW = re.compile(r"(HG_[A-Z_]+)\s*/\s*(P0|P1|N/A)\s*[：:]\s*([^；;]+)")

#: 要求的重要性档位。只取三档，与准入的 ``BLOCK/HOLD/WARN`` 分级同构：
#: 档位的**量**（哪些算 blocking）由题卡文本决定，不在这里发明。
IMPORTANCE_MUST = "must"           # 必答，缺失即实质未覆盖
IMPORTANCE_EXPECTED = "expected"   # 期望具备，缺失按重要性扣分
IMPORTANCE_CONTEXT = "context_only"  # 背景性要求，只作上下文，不直接给分

#: 从要素文本推断主责维度的关键词表。**只在 ``【人工Judge】`` 条目上使用**：
#: ``【Validator可核】`` 条目一律记 ``L1_COVERAGE``，理由见 ``_primary_dimension``。
#: 顺序有意义——先匹配到的先算。
_DIMENSION_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("L1_EVIDENCE", ("来源", "引用", "官方", "公告", "可定位", "证据")),
    ("L1_CORRECTNESS", ("数值", "单位", "口径", "同比", "日期", "时点", "期间", "实体", "代码", "价格")),
    ("L1_DELIVERABLE", ("表格", "表头", "分隔行", "字段清楚", "语法有效", "文档", "交付")),
    ("L1_COVERAGE", ("覆盖", "完整", "截断", "缺失", "范围", "遗漏")),
    ("L1_MULTITURN", ("轮", "追问", "上一轮")),
)

#: ``【Validator可核】`` 条目一律归到覆盖度。
#:
#: 这不是"关键词没匹配上"的兜底，是方案 §9.3 的规定：覆盖度这一维在 Validator
#: 侧的职责就是「Requirements、字段、文件和必答主题的**存在与可定位性**」。
#: 一条要素（如"证券实体：恒生电子或600570"）的**内容**确实属于正确性，但
#: Validator 对它的检查只回答"出现了没有"。把 ``primary_dimension`` 记成
#: 正确性会让这条要求在正确性名下被"已核验"，而实际只核了存在性——正是 §9.4
#: 「关键词存在检查不得直接生成正确性分」要防的事。内容的正确性由 Judge 侧的
#: 相应要求承担（见 ``card_must_hit`` 的 ``责任方 = Judge`` 条目）。
_VALIDATOR_ELEMENT_DIMENSION = "L1_COVERAGE"


def _importance_for(text: str) -> str:
    """按题卡措辞定重要性档。

    目前只有一条规则：题面用「不得/必须/严格/禁止」写死的条目算 ``must``，
    其余一律 ``expected``。**不**按 ``【Validator可核】``/``【人工Judge】`` 分档——
    这两类在题卡里是"归谁核"的标注，不是"多重要"的标注，混用会让 coverage 的
    必答集合与冻结合同的关键词组脱钩，那正是本次要修的病。
    """
    if re.search(r"不得|必须|严格|禁止", text):
        return IMPORTANCE_MUST
    return IMPORTANCE_EXPECTED


def _primary_dimension(text: str, *, tag: str = "", ownership: dict[str, str] | None = None) -> str:
    """定主责维度：``【Validator可核】`` 一律覆盖度，``【人工Judge】`` 按内容判。

    判定顺序：归属标签 → 关键词 → ``ownership`` 里第一个需要判分的维度 → 覆盖度。
    ``ownership`` 兜底只取**已被声明为会判分**的维度（``hybrid`` /
    ``validator_only`` / ``judge_only``），避免把一条要求挂到 ``not_applicable``
    的维度上——那条要求会从此谁也不查。
    """
    if tag == "Validator可核":
        return _VALIDATOR_ELEMENT_DIMENSION
    for dimension, keywords in _DIMENSION_KEYWORDS:
        if any(keyword in text for keyword in keywords):
            return dimension
    if ownership:
        for dimension in config.DIMENSIONS:
            if ownership.get(dimension) not in {None, "", "not_applicable"}:
                return dimension
    return "L1_COVERAGE"


def _acceptance_rule(*, tag: str, dimension: str) -> dict[str, Any]:
    """验收规则：**怎么算满足**，以及由谁判。

    ``verify`` 只声明**该由哪一侧来判**，不预判结论。``validator_keyword_group``
    表示"存在性由 Validator 按冻结关键词组核"（§9.3 把「Requirements…的存在与
    可定位性」归给 Validator），``judge`` 表示"是否实质回答由 Judge 判"。
    """
    if tag == "Validator可核":
        return {
            "verify": "validator_keyword_group",
            "dimension": dimension,
            "note": "存在与可定位性由 Validator 按冻结关键词组核验；是否实质回答由 Judge 判（§9.3）",
        }
    return {
        "verify": "judge",
        "dimension": dimension,
        "note": "实质性与质量由 Judge 独立盲评；Validator 不按关键词给分（§9.3/§9.4）",
    }


def _make_id(task_id: str, index: int) -> str:
    """稳定编号：``REQ-<TID>-<NNN>``。

    按**来源顺序**编号（题卡要素组 → 题卡 Judge 项 → HardGate 条件），所以同一份
    题卡反复编译得到同一串编号；题卡改一条，只有那条之后的编号可能位移。**不**用
    文本哈希做编号——哈希会随标点变动，人读报告时对不上号。
    """
    return f"REQ-{task_id}-{index:03d}"


def requirements_for(
    question: Any,
    *,
    ownership: dict[str, str] | None = None,
    keyword_groups: Iterable[Iterable[str]] | None = None,
) -> list[dict[str, Any]]:
    """把一张题卡展开成原子要求清单。

    ``keyword_groups`` 传进来时，要素组会带上它对应的关键词组——**逐位绑定**，
    依据是上面 docstring 里那四路同数的实测。两边数目不一致时不做位移猜测：
    该组照常产出，``keyword_group`` 记 ``None`` 并把 ``binding`` 标成
    ``unbound``，让不一致在产物里看得见，而不是被一个凑出来的下标盖住。
    """
    groups = [list(g) for g in (keyword_groups or [])]
    task_id = str(question.task_id)
    out: list[dict[str, Any]] = []
    index = 0

    rows = _ELEMENT_ROW.findall(question.validator_elements or "")
    groups_ok = len(groups) == len(rows)
    for position, (_number, text) in enumerate(rows):
        index += 1
        dimension = _primary_dimension(text, tag="Validator可核", ownership=ownership)
        group = groups[position] if groups_ok and position < len(groups) else None
        out.append({
            "requirement_id": _make_id(task_id, index),
            "text": text,
            "source": "card_validator_elements",
            "requirement_group": f"{position + 1}/{len(rows)}",
            "importance": _importance_for(text),
            "primary_dimension": dimension,
            "acceptance_rule": _acceptance_rule(tag="Validator可核", dimension=dimension),
            "responsibility": "Validator",
            "check_id": f"VAL-{task_id}-COVERAGE",
            "keyword_group": group,
            "keyword_binding": "positional" if group is not None else "unbound",
        })

    # 题卡里没有编号行时，退回 ``must_hit_text`` 的带标签行——两者是同一份
    # 要求的两种排版，实测 12/12 同数，但题卡格式变了也要能展开。
    tagged = _TAGGED_ROW.findall(question.must_hit_text or "")
    if not rows:
        for tag, text in tagged:
            index += 1
            dimension = _primary_dimension(text, tag=tag, ownership=ownership)
            out.append({
                "requirement_id": _make_id(task_id, index),
                "text": text,
                "source": "card_must_hit",
                "requirement_group": f"{index}/{len(tagged)}",
                "importance": _importance_for(text),
                "primary_dimension": dimension,
                "acceptance_rule": _acceptance_rule(tag=tag, dimension=dimension),
                "responsibility": "Validator" if tag == "Validator可核" else "Judge",
                "check_id": f"VAL-{task_id}-COVERAGE" if tag == "Validator可核" else None,
                "keyword_group": None,
                "keyword_binding": "not_applicable",
            })

    # 【人工Judge】项：即使有编号行也要收，它们回答的是 §9.3 归给 Judge 的那半
    # （"是否实质回答"），漏掉就会让 requirements 只覆盖"存在性"，而方案要的是
    # 两半都有。用文本去重，因为带标签行与编号行内容常相交。
    if rows:
        seen = {r["text"] for r in out}
        for tag, text in tagged:
            if tag != "人工Judge" or text in seen:
                continue
            index += 1
            dimension = _primary_dimension(text, tag=tag, ownership=ownership)
            out.append({
                "requirement_id": _make_id(task_id, index),
                "text": text,
                "source": "card_must_hit",
                "requirement_group": f"{index}/{len(tagged)}",
                "importance": _importance_for(text),
                "primary_dimension": dimension,
                "acceptance_rule": _acceptance_rule(tag=tag, dimension=dimension),
                "responsibility": "Judge",
                "check_id": None,
                "keyword_group": None,
                "keyword_binding": "not_applicable",
            })

    for hg_id, level, detail in _HARDGATE_ROW.findall(question.hardgate_text or ""):
        index += 1
        out.append({
            "requirement_id": _make_id(task_id, index),
            "text": detail.strip(),
            "source": "card_hardgate",
            "requirement_group": None,
            "importance": IMPORTANCE_MUST,
            "primary_dimension": "L1_CORRECTNESS",
            "acceptance_rule": {
                "verify": "hardgate_candidate",
                "dimension": "L1_CORRECTNESS",
                "note": "触发即进入 HardGate 候选通道，仍需人工确认（§15）",
            },
            "responsibility": "HumanAdjudication",
            "check_id": None,
            "keyword_group": None,
            "keyword_binding": "not_applicable",
            "hardgate": {"rule_id": hg_id, "level": level},
        })
    return out


def requirement_bindings(
    requirements: Iterable[dict[str, Any]],
    *,
    rules: Iterable[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """按 ``check_id`` 汇总出 Validator 侧绑定（§9.4 的十项里缺的那几项）。

    只产出**已有事实依据**的键：

    * ``requirement_ids`` —— 该 check 实际负责的要求编号；
    * ``importance`` —— 取所辖要求里最高的那一档（``must`` > ``expected`` >
      ``context_only``）。取最高而不是求平均：一个 check 只要有一项必答要求，
      它整条的判定就是必答性的；
    * ``dimension`` —— **取自规则本身**（``rules`` 里那条 ``VAL-*-COVERAGE``
      的 ``dimension``），不是从要求反推。§9.4 要的是"规则绑定维度"，规则声明
      的才是权威；要求上的 ``primary_dimension`` 是拆解时的归属，两者不一致
      说明要求被挂错了维度，此时记 ``gaps`` 并让规则的声明胜出。
    * ``evidence_refs`` —— 该 check 的判断依据**写在哪里**：冻结合同文件路径，
      以及它实际比对的关键词组。这是"依据来源"，不是"本次运行的证据"——后者要
      claim→answer_span 映射，本批 runlog 没有，见下。

    **不产出** ``claim_id`` / ``expected`` / ``actual``。理由：``expected`` /
    ``actual`` 由 evaluator 每次运行现算，在编译期写死一个值就是伪造；
    ``claim_id`` 需要答案侧的主张索引，标准 runlog 里没有（答案只有
    ``data-refId`` 锚点，指向工具调用而非主张）。这两项如实记在 ``gaps`` 里，
    不填占位符——占位符会让下游以为字段齐了。
    """
    declared = {
        str(rule.get("check_id") or ""): str(rule.get("dimension") or "")
        for rule in (rules or ())
        if isinstance(rule, dict)
    }
    ordered = (IMPORTANCE_MUST, IMPORTANCE_EXPECTED, IMPORTANCE_CONTEXT)
    merged: dict[str, dict[str, Any]] = {}
    for req in requirements:
        check_id = req.get("check_id")
        if not check_id:
            continue
        entry = merged.setdefault(str(check_id), {
            "check_id": str(check_id),
            "requirement_ids": [],
            "dimensions": [],
            "dimension": None,
            "wire_dimension": None,
            "importance": None,
            "evidence_refs": [],
            "gaps": [],
        })
        entry["requirement_ids"].append(req["requirement_id"])
        dimension = str(req.get("primary_dimension") or "")
        if dimension and dimension not in entry["dimensions"]:
            entry["dimensions"].append(dimension)
        rank = ordered.index(req["importance"]) if req["importance"] in ordered else len(ordered)
        current = entry["importance"]
        if current is None or rank < ordered.index(current):
            entry["importance"] = req["importance"]
        group = req.get("keyword_group")
        if group:
            entry["evidence_refs"].append({"kind": "keyword_group", "groups": [group]})

    for check_id, entry in merged.items():
        entry["rule_id"] = check_id
        entry["evidence_refs"].append({
            "kind": "frozen_contract",
            "path": "config/validator-judge-contract.v1.0.0.json",
        })
        entry["gaps"] = [
            "claim_id：标准 runlog 无 claim→answer_span→evidence_id 映射，本批不可得",
            "expected/actual：由 evaluator 每次运行现算，编译期不写死",
        ]
        wire = declared.get(check_id, "")
        entry["dimension"] = config.to_metric_id(wire) if wire else None
        entry["wire_dimension"] = config.to_wire(entry["dimension"]) if entry["dimension"] else None
        if not entry["dimension"]:
            entry["gaps"].append("冻结规则未声明 dimension，维度只能由要求侧推断（见 dimensions）")
        elif set(entry["dimensions"]) - {entry["dimension"]}:
            entry["gaps"].append(
                f"要求侧的主责维度 {entry['dimensions']} 与规则声明的 {entry['dimension']} "
                "不一致，以规则声明为准"
            )
    return merged


def apply_to_task(task: dict[str, Any], requirements: list[dict[str, Any]]) -> dict[str, Any]:
    """把要求清单写进 ``task_contract``（**原地改传入的副本**）。

    ``must`` 保留原样不动。它是冻结合同的字段，有 12 处下游在读（准入 A4-001、
    RES-* 检查、报告的覆盖度说明），改它的语义等于改合同。这里**新增**
    ``requirements`` 键，让「must 是字符串数组」这件事与「requirements 已结构化」
    并存——两者回答的是不同问题（合同原文 vs 展开后的原子要求）。
    """
    contract = task.setdefault("task_contract", {})
    contract["requirements"] = requirements
    contract["requirements_source"] = {
        "authority": "题卡（Smoke12 人阅版 xlsx 卡片页）",
        "derivation": "eval_suite/layer1/requirements.py:requirements_for",
        "note": "与 must 并列而非替代；must 是冻结合同原文，requirements 是 §9.2 展开结果",
    }
    return task


def summarize(requirements: list[dict[str, Any]]) -> dict[str, Any]:
    """产物可读性统计——报告用它说明"覆盖判定能指到哪一条"。"""
    by_source: dict[str, int] = {}
    by_importance: dict[str, int] = {}
    by_dimension: dict[str, int] = {}
    bound = 0
    for req in requirements:
        by_source[req["source"]] = by_source.get(req["source"], 0) + 1
        by_importance[req["importance"]] = by_importance.get(req["importance"], 0) + 1
        dimension = str(req.get("primary_dimension") or "")
        by_dimension[dimension] = by_dimension.get(dimension, 0) + 1
        if req.get("keyword_group"):
            bound += 1
    return {
        "total": len(requirements),
        "by_source": by_source,
        "by_importance": by_importance,
        "by_dimension": by_dimension,
        "keyword_bound": bound,
    }
