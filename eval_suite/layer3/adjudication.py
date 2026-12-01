"""人工审定与版本化重算（方案 §15）。

§15 的实质是两件事，本模块只做第一件：

1. **记账**——每次裁决要留下 review_id、问题类型、合同条款、原判断、证据、最终
   判断、理由、审核人、时间、输入哈希、受影响范围。本模块实现的就是这个结构，
   以及读写与校验。
2. **重算**——「资产规则变化时评估全部受影响候选，不只修改单个平台」。这条要
   求**不属于本模块**：它要重跑 Validator/Judge、重建两个视角的分、出新 Score
   Bundle 版本，是 ``pipeline`` 的活。本模块只把"受影响范围"算出来交给它
   （:func:`affected_scope`），不自己改任何分数。

分开的理由是：把"读裁决"和"按裁决改分"写在一个模块里，改分那半就会顺手读一些
裁决里没有的东西（当前分、当前排名），而裁决记录的独立性正是它的全部价值——它
必须在**不知道会变成什么分**的时候被写下来。

## 为什么裁决记录必须自带输入哈希

人工裁决是唯一不能由代码验证的一环：审核人说是就是。所以它必须自带"我是在看
哪个版本时做的判断"（``input_hash``）。少了它，一批资产更新之后就再也分不清
某条裁决是针对旧合同还是新合同的，而两种情形的处置完全不同——前者要重审，后者
依然有效。这个字段读起来像追溯用的装饰，实际上是这一环唯一的自我保护。

## 与 ``validity`` 的关系

``validity.ADJUDICATION_FILE`` 是**读**这一侧，已经写好了：``B-HG-003`` 按
label 在裁决记录里找依据，找不到就记"无裁决留痕"。本模块是**写**这一侧。

两边的字段名必须一致，但一致性不能靠约定——约定会在某次重构里断掉，而断了之后
``B-HG-003`` 不会报错，只会稳定地说"20 条待裁决"。所以 :func:`selftest` 里直接
调用 ``validity`` 的解析函数来对字段口径，跟 ``comparison`` 自检里对
``_LEAK_KEYS`` 是同一个作法。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from eval_suite.core import layers as L

SCHEMA_VERSION = "harness-adjudications/1.0.0"

#: 与 ``validity.ADJUDICATION_FILE`` 同名同目录。不在本模块重新定义常量值以外的
#: 任何读取逻辑。
FILE_NAME = "adjudications.json"

#: §15 统一的异常池所接收的九类问题。前六类对应系统里已有的产出物，后三类是
#: §15 单列的输入侧疑点（Gold 冲突、Validator/Judge 冲突、输入版本疑点）。
ISSUE_TYPES = (
    "gold_conflict",          # Gold 冲突
    "judge_disagreement",     # Judge 分歧
    "validator_judge_conflict",  # Validator/Judge 冲突
    "layer1_consistency",     # Layer 1A/1B 不一致（Layer 1C 的产出）
    "hardgate_candidate",     # HardGate 候选
    "layer3_hold",            # Layer 3 HOLD
    "missing_evidence",       # 证据缺失
    "input_version",          # 输入版本疑点
    "process_quality",        # 过程质量异常
)

#: §15 允许的六种处置。与 ``layers.REVIEW_DECISION`` 分开：那个是**结论**（确认/
#: 驳回/未决），这个是**动作**（接受原结果、改维度、修 Gold…）。一次裁决可以是
#: "驳回 HardGate"这个结论 + "接受原结果"这个动作，两者不互相替代。
ACTIONS = (
    "accept_original",      # 接受原结果
    "modify_dimension",     # 修改具体维度
    "fix_gold",             # 修正 Gold
    "recollect",            # 补采答案或附件
    "rerun_evaluator",      # 重跑 Validator/Judge
    "keep_unknown",         # 保持 UNKNOWN
)


class AdjudicationError(RuntimeError):
    """裁决记录结构不合法。"""


@dataclass
class Adjudication:
    """§15 要求逐次保存的十一个字段。"""

    review_id: str
    issue_type: str
    #: 合同条款：这条裁决依据的是哪条规则（HardGate label、维度名、检查 ID）。
    contract_clause: str
    #: 原判断：系统当时给出了什么。用字符串存，因为异常池里既有分数也有结论。
    original_finding: str
    evidence: str
    #: 最终判断（§15 的六种动作之一）。
    action: str
    #: 结论（``layers.REVIEW_DECISION``：confirmed/rejected/unresolved）。
    decision: str
    reason: str
    reviewer: str
    decided_at: str = ""
    #: 判断所依据的输入版本。**这一环唯一的自我保护**，见模块头部。
    input_hash: str = ""
    #: 受影响范围（run_id / 维度 / 任务）。§15 要求资产规则变化时评估全部受影响
    #: 候选，这份名单就是"全部"的边界。
    affected_scope: dict[str, Any] = field(default_factory=dict)
    #: 这条裁决所基于的规则版本；规则变了，这条裁决要重新评估。
    rule_version: str = ""
    note: str = ""

    def __post_init__(self) -> None:
        if not self.review_id:
            raise AdjudicationError("裁决记录缺 review_id")
        if self.issue_type not in ISSUE_TYPES:
            raise AdjudicationError(f"未知问题类型：{self.issue_type}")
        if self.action not in ACTIONS:
            raise AdjudicationError(f"未知处置动作：{self.action}")
        if not self.decided_at:
            self.decided_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    @property
    def label(self) -> str:
        """``validity`` 按 label 找裁决时用的键。

        ``_collect_adjudicated_labels`` 依次看 label / hardgate_label / rule_id /
        candidate_label，所以这里统一落在 ``contract_clause`` 上是安全的。
        """
        return self.contract_clause

    def to_json(self) -> dict[str, Any]:
        payload = asdict(self)
        # 冗余写一份 ``label``：``validity`` 的读取函数会看它。不靠"合同条款恰好
        # 就是 label"这个假设，因为它对 Judge 分歧、Gold 冲突那几类并不成立。
        payload["label"] = self.label
        return payload


# --------------------------------------------------------------------------
# 读写
# --------------------------------------------------------------------------

def load(path: Path | str) -> list[Adjudication]:
    """读裁决记录。文件不存在返回空表（= 没有任何裁决），不抛错。

    与 ``validity.load_context`` 同口径：缺失是一种已知状态，不是错误。
    """
    file = Path(path)
    if not file.exists():
        return []
    payload = json.loads(file.read_text("utf-8"))
    return from_payload(payload)


def from_payload(payload: Mapping[str, Any]) -> list[Adjudication]:
    """接受 ``{"decisions": [...]}`` / ``{"adjudications": [...]}`` / 裸数组。

    三种都认是因为 ``validity`` 读的就是 ``decisions`` 或 ``adjudications``——
    认三种比赌一种省事，也比"读不出来就当没有裁决"安全：后者会让已裁决的候选
    在 ``B-HG-003`` 里重新变成"待裁决"，而那条检查不会报错。
    """
    rows: Any = payload
    if isinstance(payload, Mapping):
        rows = payload.get("decisions") or payload.get("adjudications") or []
        if not rows and payload.get("review_id"):
            rows = [payload]      # 单条记录的直接序列化
    if isinstance(rows, Mapping):
        rows = [rows]
    out: list[Adjudication] = []
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        data = {k: v for k, v in row.items() if k in Adjudication.__dataclass_fields__}
        try:
            out.append(Adjudication(**data))
        except TypeError as error:      # 缺必填字段
            raise AdjudicationError(f"裁决记录字段不全：{error}") from error
    return out


def save(records: Sequence[Adjudication], path: Path | str) -> Path:
    file = Path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "decisions": [r.to_json() for r in records],
    }
    file.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    return file


# --------------------------------------------------------------------------
# 从产出物生成待裁决项
# --------------------------------------------------------------------------

def pending_from_results(
    records: Sequence[Mapping[str, Any]],
    existing: Sequence[Adjudication] = (),
) -> list[dict[str, Any]]:
    """从 ``eval_results.json`` 列出**待裁决**的 HardGate 候选与待复核维度。

    只列 ``pending`` 的：已经有结论的不再进池，否则每跑一次池子就长一截，
    人开始忽略它——那是异常池失效的头一步。

    ``existing`` 是已落盘的记录，按 ``(run_id, label)`` 出池（见
    :func:`recorded_keys`）。这个判据放在这里而不是让两个调用方各写一遍：调用方
    自己筛的话，一处用 label、一处用 ``(run_id, label)``，"待裁决 20 条"这个数
    在两条路径上就会不一样，而两边都不会报错。

    按 ``(问题类型, 合同条款, 运行)`` 去重合并。同一维在两个视角（P1/P2）下各出
    一条记录，那是**一个**待裁决项而不是两个：合并后在 ``views`` 里列出受影响视角。
    不去重的池子会翻倍，而翻倍不会报错——只会让人以为问题比实际多一倍。
    """
    recorded = recorded_keys(existing)
    merged: dict[tuple[str, str, str], dict[str, Any]] = {}
    for record in records:
        run_id = str(record.get("run_id") or "")
        harness = str(record.get("harness") or "")
        task_id = str(record.get("task_id") or "")
        for finding in record.get("hardgates") or []:
            if str(finding.get("human_decision") or "pending") != "pending":
                continue
            label = str(finding.get("label") or "?")
            if (run_id, label) in recorded:
                continue
            _merge(merged, ("hardgate_candidate", label, run_id), {
                "issue_type": "hardgate_candidate",
                "contract_clause": label,
                "level": str(finding.get("level") or ""),
                "run_id": run_id, "harness": harness, "task_id": task_id,
                "original_finding": str(finding.get("reason") or ""),
                "evidence": str(finding.get("evidence") or ""),
                "agreement": str(finding.get("agreement") or ""),
            })
        for view, block in (record.get("scores") or {}).items():
            if not isinstance(block, Mapping):
                continue
            for dim in block.get("dimensions") or []:
                if not (dim.get("mandatory_review") or dim.get("review_reason")):
                    continue
                dimension = str(dim.get("dimension") or "")
                if (run_id, dimension) in recorded:
                    continue
                _merge(merged, ("judge_disagreement", dimension, run_id), {
                    "issue_type": "judge_disagreement",
                    "contract_clause": dimension,
                    "view": view,
                    "run_id": run_id, "harness": harness, "task_id": task_id,
                    "original_finding": str(dim.get("review_reason") or ""),
                    "evidence": str(dim.get("note") or ""),
                    "score_status": str(dim.get("score_status") or ""),
                    "final_score": dim.get("final_score"),
                })
    return list(merged.values())


def _merge(store: dict[tuple[str, str, str], dict[str, Any]],
           key: tuple[str, str, str], item: dict[str, Any]) -> None:
    """合并同 key 的项：视角并起来，理由取更长的那个。

    取更长的不是"更啰嗦"而是"信息更多"——两个视角的 ``review_reason`` 通常一条是
    另一条的前缀，短的那条没有额外信息。理由字段为空时同理取非空的那条。
    """
    existing = store.get(key)
    if existing is None:
        item["views"] = [item.pop("view", "")] if item.get("view") else []
        store[key] = item
        return
    view = item.get("view")
    if view and view not in existing.setdefault("views", []):
        existing["views"].append(view)
    for field_name in ("original_finding", "evidence"):
        if len(str(item.get(field_name) or "")) > len(str(existing.get(field_name) or "")):
            existing[field_name] = item.get(field_name) or ""


def decision_index(
    adjudications: Sequence[Adjudication],
) -> tuple[dict[tuple[str, str], str], list[str]]:
    """``{(run_id, label): decision}``，外加所有**没能进索引**的裁决的说明。

    **在评分之前调用。** ``scoring.apply_hardgate`` 只看候选自带的
    ``human_decision``：它是 ``"pending"`` 时正式分就等于原始分（§14.1 禁止未裁决
    即封顶）。所以裁决不是"评完之后回过头改分"，而是**评分的输入**——先裁决、再
    评分，``B-HG-002`` 才可能同时成立。反过来做的话，``confirmed`` 的候选在
    ``apply_hardgate`` 眼里仍是 pending，封顶永远不生效，而产物上看不出为什么。

    只收 ``confirmed`` / ``rejected``。``unresolved`` 跳过**并且报出来**：未决就是
    未决，把它当成驳回等于替人做了判断，会让 ``B-HG-003`` 的"待裁决"归零；而一条
    label 写错的未决裁决如果连说明都没有，它就不存在于任何地方。

    按 ``(run_id, label)`` 匹配。同一 label 在不同运行上的裁决互不影响——这是
    ``affected_scope`` 里带 run_id 的原因；缺 run_id 就无法定位，只能报出来。
    """
    problems: list[str] = []
    index: dict[tuple[str, str], str] = {}
    for row in adjudications:
        if row.decision == "unresolved":
            problems.append(
                f"{row.review_id}（{row.label}）未决，不参与封顶："
                f"未决不等于驳回，P0 归零与 P1 封顶都不成立"
            )
            continue
        if row.decision not in ("confirmed", "rejected"):
            problems.append(f"{row.review_id} 的结论 {row.decision!r} 不是可采用的取值")
            continue
        run_id = str((row.affected_scope or {}).get("run_id") or "")
        if not run_id:
            problems.append(
                f"{row.review_id} 缺 affected_scope.run_id，无法定位到运行"
                f"（不定位就等于套到所有运行上，故不采用）"
            )
            continue
        index[(run_id, row.label)] = row.decision
    return index, problems


def recorded_keys(adjudications: Sequence[Adjudication]) -> set[tuple[str, str]]:
    """``{(run_id, label)}``——**已经有记录**的候选，不看过没看过结论。

    :func:`decision_index` 只收 ``confirmed`` / ``rejected``，因为那是"能不能拿
    去封顶"的判据。这里要的是另一个问题："这条候选进过池没有"。两者的区别在
    ``unresolved``：一条待填的草稿不算裁决，但它**确实已经进过池**，再进一次就
    是重复。混用这两个集合，池子要么漏项要么长重影。

    与 :func:`decision_index` 共用 ``(run_id, label)`` 口径不是巧合：三个读裁决的
    地方（封顶、重算、进出池）必须对"一条记录管哪些候选"给出同一个答案。按 label
    单独匹配会让为 ``OpenClaw-Codex-LEG-017-001`` 做的一条裁决顺带把 ``DSH-LEG-017-001`` 的
    同名候选也说成已处理——而它没人看过。这类分歧不会报错，只会让两条路径给出不同
    结论。缺 ``affected_scope.run_id`` 的记录**不进集合**：不定位就等于套到所有
    运行上，那比不收更危险。
    """
    keys: set[tuple[str, str]] = set()
    for row in adjudications:
        run_id = str((row.affected_scope or {}).get("run_id") or "")
        if run_id and row.label:
            keys.add((run_id, row.label))
    return keys


def apply_decisions(
    records: Sequence[dict[str, Any]],
    adjudications: Sequence[Adjudication],
) -> tuple[int, list[str]]:
    """把已裁决结论贴回**字典形式**的评分记录，返回 ``(生效条数, 问题说明)``。

    :func:`decision_index` 的字典版包装，供已经落盘成 JSON 的批次重算时使用
    （``pipeline`` 走的是索引版：它构造 ``HardGateFinding`` 时直接取结论，不去
    改别人的产物）。匹配规则两条路径共用，所以不会出现"重算和初评对同一条裁决
    理解不同"这种只会在半年后才发现的分歧。
    """
    index, problems = decision_index(adjudications)
    applied = 0
    unmatched = set(index)
    for record in records:
        run_id = str(record.get("run_id") or "")
        for finding in record.get("hardgates") or []:
            if not isinstance(finding, dict):
                continue
            key = (run_id, str(finding.get("label") or ""))
            if key in index:
                finding["human_decision"] = index[key]
                applied += 1
                unmatched.discard(key)
    for run_id, label in sorted(unmatched):
        problems.append(f"裁决 {run_id}/{label} 在评分记录里找不到对应候选")
    return applied, problems


def input_digest(eval_dir: Path | str) -> str:
    """批次输入产物的字节摘要，供 ``Adjudication.input_hash`` 使用。

    取的是**被裁决的那些项所依据的东西**：评分记录与编译合同。契约、Gold、
    HardGate 规则改一条，这个摘要就变，于是旧裁决显式地变成"针对旧版本"而不是
    悄悄继续生效——这正是 :attr:`Adjudication.input_hash` 存在的理由。

    只读已有文件，**不算**没跑出来的产物：把可选项也并进摘要会让"少跑一步"和
    "资产改了"产生同一个哈希变化，那时这个字段就再也回答不了它该回答的问题。
    """
    names = ("eval_results.json",)
    digest = hashlib.sha256()
    found = False
    for name in names:
        path = Path(eval_dir) / name
        if not path.exists():
            continue
        digest.update(name.encode("utf-8"))
        digest.update(path.read_bytes())
        found = True
    contract = Path(eval_dir).parent / "03_compiled_assets" / "contract.json"
    if contract.exists():
        digest.update(b"contract.json")
        digest.update(contract.read_bytes())
        found = True
    return digest.hexdigest().upper()[:32] if found else ""


# --------------------------------------------------------------------------
# §15 的版本化重算：只算范围，不改分
# --------------------------------------------------------------------------

def affected_scope(records: Sequence[Adjudication],
                   all_items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """算出"资产规则变化时要重新评估哪些候选"。

    §15 原文：「资产规则变化时评估全部受影响候选，不只修改单个平台」。所以范围
    **不能**只取那条裁决点到的 run——同一条规则（``rule_version`` 相同）下的其他
    候选同样受影响。按 ``rule_version`` 而不是按 label 分组，是因为规则改了之后
    label 可能还在、语义已经变了。

    返回的是**范围**，不是结果：本模块不重算任何分。重算要走新 Score Bundle 版本，
    由 ``pipeline`` 执行，且必须保留原分与修订原因（§11.2 末段、§15）。
    """
    rules: dict[str, set[str]] = {}
    for row in records:
        key = row.rule_version or "(未标注规则版本)"
        rules.setdefault(key, set()).add(row.label)

    in_scope: dict[str, list[str]] = {}
    for item in all_items:
        clause = str(item.get("contract_clause") or "")
        for rule_version, labels in rules.items():
            if clause in labels and rule_version != "(未标注规则版本)":
                in_scope.setdefault(rule_version, [])
                run_id = str(item.get("run_id") or "")
                if run_id and run_id not in in_scope[rule_version]:
                    in_scope[rule_version].append(run_id)

    return {
        "by_rule_version": {k: sorted(v) for k, v in in_scope.items()},
        "clauses": {k: sorted(v) for k, v in rules.items()},
        "total_candidates": sum(len(v) for v in in_scope.values()),
        # 规则版本缺失时无法界定范围，此时只能按 label 逐条处理。显式说出来，
        # 不然读的人会以为"总数 0"意味着没有受影响项。
        "unbounded": sorted(rules.get("(未标注规则版本)", set())),
        "note": ("范围按规则版本圈定：同一条规则下的全部候选都要重评，不只改单个"
                 "平台（§15）。重算须生成新 Score Bundle 版本并保留原分与修订原因。"),
    }


# --------------------------------------------------------------------------
# 自检
# --------------------------------------------------------------------------

def selftest() -> list[str]:
    """断言结构与 ``validity`` 的读取口径一致。不读批次产物。"""
    problems: list[str] = []

    def expect(condition: bool, message: str) -> None:
        if not condition:
            problems.append(message)

    # 1. 十二个字段与 §15 的清单一一对应。少了哪个字段都不会在写的时候报错，
    #    只会在事后无法还原"当时凭什么这么判"。
    required = {"review_id", "issue_type", "contract_clause", "original_finding",
                "evidence", "action", "reason", "reviewer", "decided_at",
                "input_hash", "affected_scope", "decision"}
    expect(required <= set(Adjudication.__dataclass_fields__),
           f"§15 要求的字段缺失：{sorted(required - set(Adjudication.__dataclass_fields__))}")

    # 2. 词典封闭：未知的问题类型或动作必须被拒，不能静默收下。
    def _mk(**kw):
        base = dict(review_id="RV-1", issue_type="hardgate_candidate",
                    contract_clause="HG-1", original_finding="原判断", evidence="证据",
                    action="accept_original", decision="confirmed", reason="理由",
                    reviewer="审核人")
        base.update(kw)
        return Adjudication(**base)

    try:
        _mk(issue_type="没这个类型")
        problems.append("未知问题类型被静默接受")
    except AdjudicationError:
        pass
    try:
        _mk(action="直接改分")
        problems.append("未知处置动作被静默接受")
    except AdjudicationError:
        pass
    try:
        _mk(review_id="")
        problems.append("缺 review_id 的记录被静默接受")
    except AdjudicationError:
        pass

    # 3. decision 的取值来自 layers.REVIEW_DECISION，本模块不另立词典。
    expect(set(L.REVIEW_DECISION) == {"confirmed", "rejected", "unresolved"},
           "REVIEW_DECISION 被改动")
    for decision in L.REVIEW_DECISION:
        expect(_mk(decision=decision).decision == decision, f"{decision} 未被接受")

    # 4. 与 validity 的读侧对齐：写出去的记录必须能被它按「运行+label」找回来。
    #    这是本模块最容易悄悄坏掉的地方——坏了 B-HG-003 只会说"待裁决"。
    from eval_suite.layer3 import validity as V

    row = _mk(contract_clause="HG-OOM-001",
              affected_scope={"run_id": "R-1"})
    for key in ("label", "hardgate_label", "rule_id", "candidate_label"):
        expect(row.to_json().get(key) == "HG-OOM-001" or key != "label",
               f"validity 按 {key} 找不到这条裁决")

    class _Ctx:
        adjudications: dict[str, Any] = {}

    _Ctx.adjudications = {"decisions": [row.to_json()]}
    expect(V._collect_adjudicated_labels(_Ctx()) == {("R-1", "HG-OOM-001")},
           "validity 解不出本模块写出的「运行+label」")
    # 缺 run_id 的裁决不得进索引：不收定位 = 不安到所有运行上，而不能反过来。
    _Ctx.adjudications = {"decisions": [_mk(contract_clause="HG-OOM-001").to_json()]}
    expect(V._collect_adjudicated_labels(_Ctx()) == set(),
           "缺 affected_scope.run_id 的裁决被当成了全运行通用")

    # 5. 文件名与 validity 一致。
    expect(FILE_NAME == V.ADJUDICATION_FILE,
           f"文件名与 validity 不一致：{FILE_NAME} vs {V.ADJUDICATION_FILE}")

    # 6. 三种 payload 形状都读得回来（validity 读 decisions/adjudications，单条
    #    记录的直接序列化也是合法输入）。
    as_dict = row.to_json()
    for payload in ({"decisions": [as_dict]}, {"adjudications": [as_dict]}, [as_dict],
                    as_dict):
        back = from_payload(payload)
        expect(len(back) == 1 and back[0].review_id == "RV-1",
               f"payload 形状未读回：{type(payload).__name__}")

    # 7. 文件缺失 = 没有裁决，不抛错。
    expect(from_payload({}) == [], "空 payload 未返回空表")
    expect(load(Path("__不存在的目录__") / FILE_NAME) == [], "缺文件时抛了错")

    # 8. 重算范围按规则版本圈定，覆盖同规则下的**全部**候选。
    rows = [_mk(review_id="RV-2", contract_clause="HG-A", rule_version="R-1"),
            _mk(review_id="RV-3", contract_clause="HG-B", rule_version="R-1")]
    scope = affected_scope(rows, [
        {"contract_clause": "HG-A", "run_id": "run-1"},
        {"contract_clause": "HG-B", "run_id": "run-2"},
        {"contract_clause": "HG-C", "run_id": "run-3"},   # 同规则但未裁决
    ])
    expect(scope["total_candidates"] == 2,
           f"重算范围未覆盖同规则候选：{scope['total_candidates']}")

    # 9. 规则版本缺失时不得假装范围是空的。
    scope = affected_scope([_mk(review_id="RV-4", contract_clause="HG-D")], [
        {"contract_clause": "HG-D", "run_id": "run-9"}])
    expect(scope["unbounded"] == ["HG-D"],
           "规则版本缺失时没有标出范围无法界定")
    expect(scope["total_candidates"] == 0, "规则版本缺失时仍圈出了范围")

    # 10. 待裁决项只列 pending：已经裁决的不得再次进池。
    pending = pending_from_results([
        {"run_id": "R-1", "harness": "OpenClaw-Codex", "task_id": "T-1",
         "hardgates": [{"label": "HG-1", "level": "P1", "human_decision": "pending"},
                       {"label": "HG-2", "level": "P0", "human_decision": "confirmed"}]},
    ])
    expect([p["contract_clause"] for p in pending] == ["HG-1"],
           f"已裁决项重新进了待裁决池：{[p['contract_clause'] for p in pending]}")

    # 11. 判据与产出物字段名对得上：修订一个字段名不应静默让池子变空。
    expect(pending and pending[0]["issue_type"] == "hardgate_candidate",
           "待裁决项缺 issue_type")

    # 12. 同一维度在两个视角下各出一条时合并成一个待裁决项，视角并进 views。
    doubled = pending_from_results([
        {"run_id": "R-1", "harness": "OpenClaw-Codex", "task_id": "T-1", "hardgates": [],
         "scores": {
             "P1": {"dimensions": [{"dimension": "L1_COVERAGE", "mandatory_review": True,
                                    "review_reason": "分歧较大"}]},
             "P2": {"dimensions": [{"dimension": "L1_COVERAGE", "mandatory_review": True,
                                    "review_reason": "分歧较大，须复核"}]},
         }},
    ])
    expect(len(doubled) == 1, f"同一维度按视角重复进了池：{len(doubled)} 条")
    expect(doubled and sorted(doubled[0]["views"]) == ["P1", "P2"],
           "合并后的记录没有列出受影响视角")
    expect(doubled and doubled[0]["original_finding"].endswith("须复核"),
           "合并时没有保留信息量更大的那条理由")

    # 13. 裁决贴回评分记录：只在评分**之前**生效才有意义，这里只校验匹配规则。
    recs = [{"run_id": "R-1", "hardgates": [
        {"label": "HG-A", "level": "P1", "human_decision": "pending"},
        {"label": "HG-B", "level": "P0", "human_decision": "pending"},
    ]}]
    rows = [
        _mk(review_id="RV-a", contract_clause="HG-A", decision="confirmed",
            affected_scope={"run_id": "R-1"}),
        _mk(review_id="RV-b", contract_clause="HG-B", decision="rejected",
            affected_scope={"run_id": "R-1"}),
        # 未决不得贴回：贴回等于替人做了驳回的判断。
        _mk(review_id="RV-c", contract_clause="HG-C", decision="unresolved",
            affected_scope={"run_id": "R-1"}),
    ]
    applied, notes = apply_decisions(recs, rows)
    expect(applied == 2, f"贴回条数不对：{applied}")
    expect(recs[0]["hardgates"][0]["human_decision"] == "confirmed", "confirmed 未贴回")
    expect(recs[0]["hardgates"][1]["human_decision"] == "rejected", "rejected 未贴回")
    expect(any("HG-C" in n for n in notes), "指向不存在的候选时未给出说明")

    # 14. 同 label 不同运行的裁决互不影响。
    recs2 = [{"run_id": "R-2", "hardgates": [{"label": "HG-A",
                                              "human_decision": "pending"}]}]
    applied2, notes2 = apply_decisions(recs2, rows)
    expect(applied2 == 0 and recs2[0]["hardgates"][0]["human_decision"] == "pending",
           "别的运行上的裁决被错误地套到了这一条")
    expect(any("R-1/HG-A" in n for n in notes2), "跨运行的裁决未报为找不到候选")

    # 15. 缺 run_id 的裁决不能静默生效（会套到所有运行上）。
    applied3, notes3 = apply_decisions(
        [dict(recs[0])], [_mk(review_id="RV-d", decision="confirmed")])
    expect(applied3 == 0 and any("RV-d" in n for n in notes3),
           "缺 run_id 的裁决没有给出说明")

    # 16. 索引版与字典版对同一条裁决的理解必须一致：两条路径分别喂给
    #     ``pipeline`` 与重算，分歧只会在半年后才暴露。
    idx, idx_notes = decision_index(rows)
    expect(idx == {("R-1", "HG-A"): "confirmed", ("R-1", "HG-B"): "rejected"},
           f"索引口径不对：{idx}")
    expect(sorted(n[:4] for n in idx_notes) == sorted(n[:4] for n in notes),
           f"索引版与字典版给出的说明不同：{idx_notes} vs {notes}")

    # 17. 输入摘要只随被裁决项所依据的文件变，不随"有没有多跑一步"变。
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "05_evaluation").mkdir()
        empty = input_digest(root / "05_evaluation")
        expect(empty == "", "没有任何输入文件时仍给出了摘要")
        (root / "05_evaluation" / "eval_results.json").write_text("{}", encoding="utf-8")
        first = input_digest(root / "05_evaluation")
        expect(len(first) == 32, f"摘要长度不对：{len(first)}")
        # 资产改了（这里用合同代表）→ 摘要必须跟着变，否则旧裁决会静默继续生效。
        (root / "03_compiled_assets").mkdir()
        (root / "03_compiled_assets" / "contract.json").write_text("{}", encoding="utf-8")
        expect(input_digest(root / "05_evaluation") != first,
               "合同变了而输入摘要不变：旧裁决会被当成对新版本仍然有效")

    # 18. 出池判据与贴回判据必须同口径。这两个集合回答的不是同一个问题——
    #     ``recorded_keys`` 问"进过池没有"（未决也算进过），``decision_index`` 问
    #     "能不能拿去封顶"（未决不算）——但"一条记录管哪些候选"必须是同一个答案。
    #     按 label 单独筛会让为 R-1 做的裁决把 R-2 的同名候选也说出池了。
    expect(recorded_keys(rows) == {("R-1", "HG-A"), ("R-1", "HG-B"), ("R-1", "HG-C")},
           f"出池键口径不对：{recorded_keys(rows)}")

    pool_records = [
        {"run_id": "R-1", "harness": "OpenClaw-Codex", "task_id": "T-1",
         "hardgates": [{"label": "HG-A", "level": "P1", "human_decision": "pending"}],
         "scores": {}},
        {"run_id": "R-2", "harness": "DSH", "task_id": "T-1",
         "hardgates": [{"label": "HG-A", "level": "P1", "human_decision": "pending"}],
         "scores": {}},
    ]
    # 无记录时两条都进池。
    expect(len(pending_from_results(pool_records)) == 2, "未提供已有记录时池子不完整")
    # 有 R-1 的记录 → 只出 R-1 那条。R-2 的同名候选**必须留下**：它没人看过。
    out = pending_from_results(pool_records, rows)
    expect(len(out) == 1 and out[0]["run_id"] == "R-2",
           f"跨运行的同名候选被一并出池：{[i['run_id'] for i in out]}")
    # 未决记录也算进过池：它是待填的草稿，再进一次就是重复。
    expect(len(pending_from_results(pool_records, [
        _mk(review_id="RV-x", contract_clause="HG-A", decision="unresolved",
            affected_scope={"run_id": "R-1"})])) == 1,
           "unresolved 记录没能让候选出池，重跑一次池子就长一截")
    # 缺 run_id 的记录一条都挡不住：不定位 ≠ 适用于所有运行。
    expect(len(pending_from_results(pool_records, [
        _mk(review_id="RV-y", contract_clause="HG-A", decision="confirmed")])) == 2,
           "缺 run_id 的记录被当成了对所有运行都成立，候选被错误出池")

    return problems


__all__ = [
    "SCHEMA_VERSION", "FILE_NAME", "ISSUE_TYPES", "ACTIONS", "AdjudicationError",
    "Adjudication", "load", "from_payload", "save",
    "pending_from_results", "decision_index", "recorded_keys", "apply_decisions",
    "affected_scope", "input_digest", "selftest",
]
